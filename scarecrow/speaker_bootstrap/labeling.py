"""Interactive per-cluster speaker labeling loop."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.diarizer import (
    read_events,
    save_segment_overrides,
    save_speaker_overrides,
)
from scarecrow.speaker_library import (
    SampleMeta,
    SpeakerLibrary,
)

from . import precompute
from .discovery import log
from .playback import _audio_path_for_channel, _default_play_fn
from .sidecars import (
    _extract_segment_cluster_samples,
    _get_centroid_embedding,
    _load_diar_sidecar,
    _load_emb_sidecar,
    _longest_occurrence_duration,
)

# ---------------------------------------------------------------------------
# Label session — public types
# ---------------------------------------------------------------------------


@dataclass
class LabelResult:
    """Result returned by :func:`label_session`.

    Attributes:
        session_dir: The session directory that was labeled.
        flat_speakers_json: Mapping of cluster label → name, only for labels
            that were consistently assigned the same name across every segment.
        segments_provenance: Nested mapping ``{seg_num_str: {label: name}}``
            capturing per-segment decisions.
        admitted_samples: List of sample_ids returned from
            :meth:`~SpeakerLibrary.admit` calls.
        conflict_warnings: Human-readable lines about multi-segment label
            conflicts (same cluster label, different names in different segs).
        skipped_clusters: List of ``(segment_number, cluster_label)`` tuples
            for clusters the user explicitly skipped.
        quit_requested: ``True`` if the session loop exited because the user
            pressed ``q`` / Ctrl-C / sent EOF. The ``--all-pending`` batch
            driver checks this to stop iterating sessions instead of moving
            on to the next one.
    """

    session_dir: Path
    flat_speakers_json: dict[str, str] = field(default_factory=dict)
    segments_provenance: dict[str, dict[str, str]] = field(default_factory=dict)
    admitted_samples: list[str] = field(default_factory=list)
    conflict_warnings: list[str] = field(default_factory=list)
    skipped_clusters: list[tuple[int, str]] = field(default_factory=list)
    quit_requested: bool = False


# ---------------------------------------------------------------------------
# Label session — core interactive loop
# ---------------------------------------------------------------------------


def label_session(
    session_dir: Path,
    library: SpeakerLibrary,
    *,
    transcript_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    play_fn: Callable[[Path, float, float], None] | None = None,
) -> LabelResult:
    """Interactive per-(segment, cluster) labeling loop.

    For each ``(segment, cluster)`` pair discovered from diarization sidecars:

    1. Compute a prefill suggestion from the library (D5), the sidecar's
       ``mic_speaker`` field (D7), or the legacy ``speaker_names`` hint.
    2. Display segment index, cluster label, total speaking duration, and up
       to 2 transcript samples.
    3. Offer a batch-accept prompt when one or more high-confidence or
       mic-prefill suggestions are available.
    4. Per-cluster: prompt the user to accept/type/play/skip/quit.
    5. On accept: look up the centroid embedding from the embeddings sidecar
       and admit ONE sample (the longest-duration occurrence in this segment)
       to the library, via :meth:`SpeakerLibrary.commit` (reload-mutate-save
       under an flock so a concurrent writer's admissions aren't clobbered).
    6. After the loop: write ``speakers_segments.json`` (always) and the flat
       ``speakers.json`` (only for cross-segment consistent labels).

    Args:
        session_dir: Completed session directory with diarization and embeddings
            sidecars produced by ``precompute_session``.
        library: Pre-loaded :class:`SpeakerLibrary` instance.
        transcript_path: Override for the transcript file location.  Defaults
            to ``session_dir / "transcript.jsonl"``.
        input_fn: Callable with the same signature as the built-in ``input``.
            Injectable for tests.
        output_fn: Callable with the same signature as the built-in ``print``.
            Injectable for tests.
        play_fn: Callable ``(audio_path, start_s, duration_s) -> None`` for
            snippet playback.  Defaults to :func:`_default_play_fn`.

    Returns:
        :class:`LabelResult` summarising decisions, admissions, conflicts, and
        skipped clusters.
    """
    if play_fn is None:
        play_fn = _default_play_fn

    tx_path = transcript_path or (session_dir / "transcript.jsonl")
    events = read_events(tx_path) if tx_path.exists() else []

    n_segments = precompute._count_segments(tx_path) if tx_path.exists() else 1

    # Build per-(segment, cluster) sample info
    seg_cluster_info = _extract_segment_cluster_samples(session_dir, n_segments, events)

    # Enumerate all (seg, label) pairs in order
    all_pairs: list[tuple[int, str]] = []
    for seg in sorted(seg_cluster_info.keys()):
        for label in sorted(seg_cluster_info[seg].keys()):
            all_pairs.append((seg, label))

    if not all_pairs:
        output_fn("No diarization sidecars found — nothing to label.")
        return LabelResult(session_dir=session_dir)

    # ------------------------------------------------------------------
    # Pre-compute suggestions for every pair
    # ------------------------------------------------------------------

    def _get_suggestion(seg: int, label: str) -> tuple[str | None, bool]:
        """Return (suggestion_text, batch_eligible) for a cluster.

        Batch eligible means the user can accept in one pass without
        reviewing the cluster individually.
        """
        info = seg_cluster_info[seg][label]
        sidecar = None
        channel = info.get("channel") or "sys"
        sidecar = _load_diar_sidecar(session_dir, channel, seg)

        # D7: mic auto-prefill
        if sidecar and channel == "mic":
            mic_speaker = sidecar.get("mic_speaker")
            if mic_speaker:
                return mic_speaker, True

        # D5: library match on centroid embedding
        emb = _get_centroid_embedding(session_dir, channel, seg, label)
        if emb is not None:
            matches = library.match(emb)
            if matches:
                best = matches[0]
                if best.tier == "high":
                    return f"looks like {best.name} ({best.score:.2f})", True
                elif best.tier == "low":
                    return f"possibly {best.name} ({best.score:.2f})", False

        # Legacy speaker_names hint (position-order)
        if sidecar:
            speaker_names = sidecar.get("speaker_names", [])
            if speaker_names:
                all_labels = sorted({s["speaker"] for s in sidecar.get("segments", [])})
                try:
                    idx = all_labels.index(label)
                    if idx < len(speaker_names):
                        return speaker_names[idx], False
                except ValueError:
                    pass

        return None, False

    suggestions: dict[tuple[int, str], tuple[str | None, bool]] = {}
    batch_eligible_pairs: list[tuple[int, str]] = []
    for seg, label in all_pairs:
        sugg, eligible = _get_suggestion(seg, label)
        suggestions[(seg, label)] = (sugg, eligible)
        if eligible and sugg is not None:
            batch_eligible_pairs.append((seg, label))

    # ------------------------------------------------------------------
    # Batch-accept prompt
    # ------------------------------------------------------------------

    # Map from suggestion text → resolved name (strip the "looks like X (0.78)" part)
    def _name_from_suggestion(sugg: str) -> str:
        """Extract speaker name from a formatted suggestion string."""
        if sugg.startswith("looks like "):
            # "looks like Mike (0.78)" → "Mike"
            rest = sugg[len("looks like ") :]
            paren = rest.rfind(" (")
            return rest[:paren] if paren != -1 else rest
        if sugg.startswith("possibly "):
            rest = sugg[len("possibly ") :]
            paren = rest.rfind(" (")
            return rest[:paren] if paren != -1 else rest
        # mic_speaker — plain name
        return sugg

    # Pairs we will process manually (starts as all_pairs, minus batch-accepted)
    pairs_to_process = list(all_pairs)

    # decisions[(seg, label)] = name or None (skipped)
    decisions: dict[tuple[int, str], str | None] = {}

    if batch_eligible_pairs:
        n = len(batch_eligible_pairs)
        output_fn(f"Auto-accept {n} high-confidence + mic suggestion(s)? [Y/n]: ")
        try:
            ans = input_fn("").strip().lower()
        except EOFError:
            ans = "y"
        except KeyboardInterrupt:
            # Ctrl-C at the batch-accept prompt → treat as decline, fall through
            # to the per-cluster loop where another Ctrl-C will trigger graceful
            # exit. Newline keeps the terminal output tidy.
            output_fn("")
            ans = "n"

        if ans in ("", "y"):
            for pair in batch_eligible_pairs:
                sugg, _ = suggestions[pair]
                if sugg is not None:
                    decisions[pair] = _name_from_suggestion(sugg)
            # Remove batch-accepted from manual loop
            pairs_to_process = [p for p in all_pairs if p not in decisions]

    # ------------------------------------------------------------------
    # Per-cluster interactive loop
    # ------------------------------------------------------------------

    result = LabelResult(session_dir=session_dir)

    def _format_duration(seconds: float) -> str:
        """Return e.g. ``"1m20s"`` or ``"45s"``."""
        s = round(seconds)
        if s >= 60:
            return f"{s // 60}m{s % 60}s"
        return f"{s}s"

    total_pairs = len(all_pairs)
    pair_index = {pair: i + 1 for i, pair in enumerate(all_pairs)}

    quit_requested = False
    for seg, label in pairs_to_process:
        if quit_requested:
            break

        info = seg_cluster_info[seg][label]
        sugg, _ = suggestions[(seg, label)]
        idx = pair_index[(seg, label)]

        # Display cluster header
        dur_str = _format_duration(info["duration_s"])
        output_fn(f"  [seg {seg}, {idx}/{total_pairs}] {label} — {dur_str} speaking")
        for sample_text in info["samples"]:
            output_fn(f'    "{sample_text}"')

        sugg_display = f" [{sugg}]" if sugg else ""
        prompt = f"  Name{sugg_display}: "

        # Auto-play the snippet so the user doesn't have to type 'p' every
        # time — they need to hear the voice to identify it. play_fn is a
        # no-op when --no-play was passed (see _cmd_label), so this respects
        # the existing opt-out flag without a separate toggle.
        channel = info.get("channel", "sys")
        audio_path = _audio_path_for_channel(session_dir, channel, seg)
        if audio_path is not None and info["duration_s"] > 0:
            start, end = info["longest_occurrence"]
            play_fn(audio_path, start, end - start)

        # Per-cluster input loop (handle play)
        name: str | None = None
        while True:
            try:
                raw = input_fn(prompt).strip()
            except EOFError:
                log.info("EOF received in label loop — saving partial results")
                quit_requested = True
                break
            except KeyboardInterrupt:
                # Ctrl-C → graceful quit. Same effect as 'q': partial decisions
                # already in `decisions` get admitted, provenance gets written,
                # library.commit() runs (reload-mutate-save). Newline keeps the
                # prompt output tidy since the shell printed "^C" mid-line.
                output_fn("")
                log.info("KeyboardInterrupt received — saving partial results")
                quit_requested = True
                result.skipped_clusters.append((seg, label))
                break

            if raw.lower() == "q":
                quit_requested = True
                result.skipped_clusters.append((seg, label))
                break
            elif raw.lower() == "s":
                result.skipped_clusters.append((seg, label))
                break
            elif raw.lower() == "p":
                # Play snippet
                channel = info.get("channel", "sys")
                audio_path = _audio_path_for_channel(session_dir, channel, seg)
                if audio_path is not None:
                    start, end = info["longest_occurrence"]
                    play_fn(audio_path, start, end - start)
                else:
                    output_fn("  (no audio file found for playback)")
                # Stay in the loop for user to decide
                continue
            elif raw == "" and sugg is not None:
                # Accept suggestion
                name = _name_from_suggestion(sugg)
                break
            elif raw:
                name = raw
                break
            else:
                # Empty input, no suggestion — stay in loop
                output_fn("  (type a name, 's' to skip, 'p' to play, 'q' to quit)")

        if name is not None:
            decisions[(seg, label)] = name

    # Apply batch-accepted decisions too (already in decisions dict)
    # They're not in pairs_to_process but are already in decisions

    # ------------------------------------------------------------------
    # Admit to library + build provenance
    # ------------------------------------------------------------------

    from scarecrow.recording_speaker_splits import (
        MixedClusterExclusionCache,
        cluster_is_mixed_excluded,
    )

    exclusion_cache = MixedClusterExclusionCache()

    def _do_admissions(fresh: SpeakerLibrary) -> None:
        for seg, label in all_pairs:
            name = decisions.get((seg, label))
            if name is None:
                # Not decided (skipped or quit before reaching)
                if (seg, label) not in result.skipped_clusters:
                    # quit_requested — record as skipped for completeness
                    pass
                continue

            info = seg_cluster_info[seg][label]
            channel = info.get("channel", "sys")
            emb_sidecar = _load_emb_sidecar(session_dir, channel, seg)
            run_id = (
                emb_sidecar.get("run_id") if isinstance(emb_sidecar, dict) else None
            )
            if cluster_is_mixed_excluded(
                session_dir,
                run_id,
                seg,
                channel,
                label,
                cache=exclusion_cache,
            ):
                log.info(
                    "Skipping excluded mixed cluster %s seg%d %s %s",
                    session_dir.name,
                    seg,
                    channel,
                    label,
                )
                continue
            seg_str = str(seg)

            # Record in provenance
            if seg_str not in result.segments_provenance:
                result.segments_provenance[seg_str] = {}
            result.segments_provenance[seg_str][label] = name

            duration_s = _longest_occurrence_duration(info.get("longest_occurrence"))
            if duration_s is None:
                log.info(
                    "No uninterrupted occurrence for %s seg%d %s; "
                    "confirmed name remains saved",
                    session_dir.name,
                    seg,
                    label,
                )
                continue

            # Attempt library admission
            emb = _get_centroid_embedding(session_dir, channel, seg, label)
            if emb is None:
                log.warning(
                    "No embedding for (%s, seg%d, %s) — skipping library admission",
                    session_dir.name,
                    seg,
                    label,
                )
                continue

            # Build metadata
            session_name = session_dir.name
            date_str = session_name[:10] if len(session_name) >= 10 else session_name

            # Look up match score at admission time
            matches = fresh.match(emb)
            sim_at_admission: float | None = None
            if matches:
                sim_at_admission = matches[0].score

            meta = SampleMeta(
                session=session_name,
                date=date_str,
                duration_s=duration_s,
                similarity_at_admission=sim_at_admission,
                embedding_model=fresh.embedding_model,
            )

            admit_result = fresh.admit(name, emb, meta)
            if admit_result.ok:
                log.info(
                    "Admitted sample %s for %r from %s seg%d %s",
                    admit_result.sample_id,
                    name,
                    session_dir.name,
                    seg,
                    label,
                )
                if admit_result.sample_id:
                    result.admitted_samples.append(admit_result.sample_id)
            else:
                log.info(
                    "Library admission rejected for %r (%s seg%d %s): %s",
                    name,
                    session_dir.name,
                    seg,
                    label,
                    admit_result.reason,
                )

    library.commit(_do_admissions)

    # ------------------------------------------------------------------
    # Write provenance sidecar (always — D6b / CR-2)
    # ------------------------------------------------------------------

    save_segment_overrides(session_dir, result.segments_provenance)

    # ------------------------------------------------------------------
    # Compute flat speakers.json (D6b)
    # ------------------------------------------------------------------

    # Collect all cluster labels across segments and check for consistency
    label_to_names: dict[str, list[tuple[int, str]]] = {}
    for seg_str, seg_decisions in result.segments_provenance.items():
        for label, name in seg_decisions.items():
            label_to_names.setdefault(label, []).append((int(seg_str), name))

    flat_mappings: dict[str, str] = {}
    for label, seg_name_pairs in label_to_names.items():
        names_used = {n for _, n in seg_name_pairs}
        if len(names_used) == 1:
            flat_mappings[label] = names_used.pop()
        else:
            # Conflict — skip this label from flat speakers.json
            parts = ", ".join(f"{n}@seg{s}" for s, n in sorted(seg_name_pairs))
            warning = (
                f"{label} split across segments ({parts}) "
                f"— not written to speakers.json"
            )
            result.conflict_warnings.append(warning)
            output_fn(f"  Warning: {warning}")

    result.flat_speakers_json = flat_mappings

    if flat_mappings:
        save_speaker_overrides(session_dir, flat_mappings)

    if exclusion_cache.unverifiable_sessions:
        output_fn(
            "  Warning: skipped speaker data from 1 recording because "
            "correction metadata could not be verified; those samples were "
            "excluded."
        )

    result.quit_requested = quit_requested
    return result
