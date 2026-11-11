"""Scoped human voice decisions, evidence loading and guarded store operations."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import NamedTuple

from .recording_document import (
    DocumentReadOnlyError,
    DocumentValidationError,
    _read_file_safe,
    compute_entry_digest,
)
from .recording_document_history import state_at
from .recording_document_mutations import require_guards
from .recording_document_projection import (
    VOICE_KEY,
    project_recording_document,
    scope_key,
)
from .recording_live_publication import (
    SelectedSummaryReleaseProof,
    hide_removed_lines,
    keep_selected_summary_current,
    set_roster_names,
)
from .recording_summary_selection import (
    metadata_correction,
    publish_metadata,
    reconcile,
    validate_mutation_id,
)
from .session_layout import (
    ARCHIVE_TURN_SPANS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    SPEAKER_OPS,
    SPEAKERS,
    SPEAKERS_SEGMENTS,
)

log = logging.getLogger(__name__)

LIVE_PUBLICATION_ACTION = "publish_live_speakers"
# Live entries carry no diarization scope; the validator requires non-empty
# strings. Reference quarantine still matches samples whose meta field is None,
# but this literal never matches a sample with real run/segment/cluster meta.
LIVE_SCOPE_PLACEHOLDER = "live"


def load_base_evidence(session: Path) -> dict:
    """Merge qualified exact post-stop names with retained legacy display evidence."""
    result = _load_legacy_base_evidence(session)
    if any(
        path.exists() or path.is_symlink()
        for path in (
            ARCHIVE_TURN_SPANS.at(session),
            ARCHIVE_TURN_SPANS_INCOMPLETE.at(session),
        )
    ):
        from .poststop_speaker_reconciliation import reconcile_recording

        result.update(reconcile_recording(session, session.name)["mapping"])
    return result


def _load_legacy_base_evidence(session: Path) -> dict:
    """Read legacy maps as unknown-run/channel evidence, never mint identity."""
    segmented = SPEAKERS_SEGMENTS.at(session)
    flat = SPEAKERS.at(session)
    path = segmented if segmented.exists() else flat
    if not path.exists():
        return {}
    try:
        data = json.loads(_read_file_safe(path))
        segments = (
            data.get("segments", {})
            if path == segmented
            else {"1": data.get("mappings", {})}
        )
        result = {}
        for segment, labels in segments.items():
            for cluster, name in labels.items():
                if isinstance(name, str) and name.strip():
                    result[scope_key(None, segment, "unknown", cluster)] = {
                        "name": name.strip(),
                        "provenance": "legacy_unknown",
                        "run_id": None,
                        "segment_id": str(segment),
                        "source": "unknown",
                        "cluster_label": cluster,
                        "remember": False,
                    }
        return result
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def consumer_projection(session: Path) -> dict | None:
    """Load the sole canonical projection when a durable transcript exists."""
    if not (session / "transcript.jsonl").exists():
        return None
    from .recording_document_store import RecordingDocumentStore

    return project_recording_document(
        RecordingDocumentStore(session.parent).load_document(session.name)
    )


def segment_mapping(
    session: Path, segment: int, source: str | None = None, run_id: str | None = None
) -> dict[str, str]:
    """Return legacy evidence plus only exact, explicit run/channel overrides."""
    projection = consumer_projection(session)
    mapping = (
        projection["effective_mapping"] if projection else load_base_evidence(session)
    )
    from .recording_document_projection import scoped_names

    return scoped_names(mapping, segment, source, run_id)


def read_voices(store, recording_id: str) -> dict:
    """Return recording_voices_v1 using the same effective mapping as snapshots."""
    doc = store.load_document(recording_id)
    projection = project_recording_document(doc)
    return {
        "schema": "recording_voices_v1",
        "recording_id": recording_id,
        "revision": doc.revision,
        "source_sha256": doc.source_sha256,
        "effective_mapping": projection["effective_mapping"],
        "mapping_digest": projection["mapping_digest"],
        "projection_digest": projection["projection_digest"],
        "entry_overrides": doc.entry_voice_overrides,
        "history_metadata": doc.history_metadata(),
    }


def assign_voice(
    store,
    recording_id: str,
    *,
    run_id: str,
    segment_id: str,
    source: str,
    cluster_label: str,
    name: str,
    expected_revision: int,
    expected_source_sha256: str,
    mutation_id: str,
    remember: bool = True,
    entry_id: str | None = None,
    confirm_whole_entry: bool = False,
    library_person_id: str | None = None,
):
    """Persist a human label only; no enrollment, embedding or inference occurs.

    Cluster decisions require proven members in the immutable transcript. An
    ambiguous entry can be named only with explicit whole-entry confirmation.
    Persistent library IDs are opaque optional values supplied by the owner.
    """
    validate_mutation_id(mutation_id)
    for value in (run_id, segment_id, source, cluster_label, name):
        if not isinstance(value, str) or not value.strip() or len(value.encode()) > 256:
            raise DocumentValidationError(
                "voice scopes and name must be bounded strings"
            )
    if (
        source not in {"mic", "sys"}
        or type(remember) is not bool
        or type(confirm_whole_entry) is not bool
    ):
        raise DocumentValidationError("invalid source or confirmation")
    if library_person_id is not None and (
        not isinstance(library_person_id, str)
        or not library_person_id
        or len(library_person_id) > 256
    ):
        raise DocumentValidationError("invalid opaque library person id")
    intent = {
        "action": "assign_voice",
        "recording_id": recording_id,
        "run_id": run_id,
        "segment_id": segment_id,
        "source": source,
        "cluster_label": cluster_label,
        "name": name.strip(),
        "remember": remember,
        "entry_id": entry_id,
        "confirm_whole_entry": confirm_whole_entry,
        "library_person_id": library_person_id,
        "source_sha256": expected_source_sha256,
    }
    request_digest = compute_entry_digest(intent)
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt
        require_guards(doc, expected_revision, expected_source_sha256)
        if doc.is_read_only or doc.has_conflict:
            raise DocumentReadOnlyError("voice assignment requires editable document")
        candidates = [
            e
            for e in doc.entries
            if e.entry_type == "transcript"
            and e.run_id == run_id
            and e.segment_id == segment_id
            and e.source == source
        ]
        if entry_id is not None:
            candidates = [e for e in candidates if e.entry_id == entry_id]
            if len(candidates) != 1 or not confirm_whole_entry:
                raise DocumentValidationError(
                    "whole-entry override requires explicit confirmation "
                    "and exact scope"
                )
        elif not any(
            e.membership_proven and e.cluster_label == cluster_label for e in candidates
        ):
            raise DocumentValidationError(
                "no proven member in requested run/segment/source"
            )
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        value = corrections.get(VOICE_KEY, {}).get(
            "value", {"assignments": {}, "entries": {}}
        )
        # Copy every layer so retained history values cannot be modified in place.
        assignments = dict(value["assignments"])
        entries = dict(value["entries"])
        decision = {**intent, "provenance": "human", "name": name.strip()}
        if entry_id is not None:
            entries[entry_id] = decision
        else:
            assignments[scope_key(run_id, segment_id, source, cluster_label)] = decision
            # Preserve the human's currently proven members across a later
            # post-stop invocation; this never labels an unproven legacy entry.
            for member in candidates:
                if member.membership_proven and member.cluster_label == cluster_label:
                    entries[member.entry_id] = {
                        **decision,
                        "entry_id": member.entry_id,
                        "confirm_whole_entry": True,
                    }
        corrections[VOICE_KEY] = metadata_correction(
            {"assignments": assignments, "entries": entries}
        )
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "assign_voice",
        )


def admission_allowed(
    *,
    confirmed: bool,
    remember: bool = True,
    confirmation_remember: bool | None = None,
    guessed: bool = False,
) -> bool:
    """Remember OFF applies equally to existing names; guesses never enroll."""
    return confirmed and not guessed and remember and confirmation_remember is not False


def corrected_origins(projection: dict) -> list[dict]:
    """Return exact corrected scopes for conservative suggestion quarantine."""
    return [
        v
        for v in [
            *projection["effective_mapping"].values(),
            *projection.get("entry_voice_overrides", {}).values(),
        ]
        if v.get("provenance") == "human"
    ]


class LiveJournalView(NamedTuple):
    """Names, removed lines and attendees folded from a live speaker journal."""

    names: dict[str, tuple[str, bool]]
    excluded: frozenset[str]
    attendees: tuple[str, ...]  # roster member names in roster order; () is open-set
    configured_entries: frozenset[str] = frozenset()


def live_journal_view(ops: list[dict], entries, *, session_dir=None) -> LiveJournalView:
    """Fold live journal ops into per-entry names, removed lines and attendees.

    Names are ``{entry_id: (name, automatic)}``. ``automatic`` is True for names
    the live system matched from the speaker library without any human label,
    merge or assign; False for human speakers (labeled or merge targets with a
    real name, or the target of a non-undone assign op). Unnamed "Speaker N"
    defaults, provisional speakers, and split lines (parent and every ``~k``
    sub-entry) are never returned, nor are removed (``exclude``) lines.

    With a roster every kept line has a member or placeholder name. A bound
    placeholder resolves to its member; an unbound one is an automatic
    ``Speaker N`` name. Only entries in ``human_entries`` are human, so one pick
    no longer marks every line of a voice human.
    """
    from .live_speaker_changes import active_ops, canonicalizer
    from .live_speaker_labels import fold, speaker_entries
    from .live_speaker_split import sub_entry_ids
    from .mic_speaker_defaults import read_session_mic_speaker_default_identity

    configured_session = (
        session_dir is not None
        and read_session_mic_speaker_default_identity(session_dir) is not None
    )
    if session_dir is None:
        state = fold(ops, speaker_entries(entries))
    else:
        from .live_speaker_journal_view import session_fold

        state = session_fold(session_dir, ops, speaker_entries(entries))
    hidden = frozenset(state.excluded)
    # The persisted transcript keeps only one entry per source line. Keep split
    # parents and derived children out of both open-set and roster overrides.
    skipped = set(state.splits) | hidden
    for parent, at_words in state.splits.items():
        skipped.update(sub_entry_ids(parent, at_words))
    if state.roster:
        picked = state.human_entries
        configured = frozenset(
            entry_id
            for entry_id, member in state.assignments.items()
            if entry_id not in skipped
            and state.speakers.get(member, {}).get("configured") is True
        )
        roster_names = {
            entry_id: (
                str(state.speakers[member]["name"]),
                bool(state.speakers[member].get("placeholder"))
                or entry_id not in picked,
            )
            for entry_id, member in state.assignments.items()
            if entry_id not in skipped and member in state.speakers
        }
        attendees = tuple(str(member["name"]) for member in state.roster)
        return LiveJournalView(roster_names, hidden, attendees, configured)
    assigned = set()
    if not configured_session:
        effective = active_ops(ops)
        canon = canonicalizer(effective)
        assigned = {
            canon(str(op["speaker_id"])) for op in effective if op.get("op") == "assign"
        }
    names: dict[str, tuple[str, bool]] = {}
    configured: set[str] = set()
    for entry_id, speaker_id in state.assignments.items():
        if entry_id in skipped or "~" in entry_id:
            continue
        info = state.speakers.get(speaker_id)
        if (
            info is None
            or (info.get("default") and not info.get("configured"))
            or info.get("provisional")
        ):
            continue
        if info.get("configured") is True:
            configured.add(entry_id)
        human = (
            bool(info["human"])
            or entry_id in state.human_entries
            or (not configured_session and speaker_id in assigned)
        )
        names[entry_id] = (str(info["name"]), not human)
    return LiveJournalView(names, hidden, (), frozenset(configured))


def live_entry_names(
    ops: list[dict], entries, *, session_dir=None
) -> dict[str, tuple[str, bool]]:
    """``{entry_id: (name, automatic)}`` per entry; see :func:`live_journal_view`."""
    return live_journal_view(ops, entries, session_dir=session_dir).names


def _human_names(names: dict[str, tuple[str, bool]]) -> tuple[dict, int]:
    """Human ``{entry_id: name}`` plus the count of automatic names left over."""
    human = {k: name for k, (name, auto) in names.items() if not auto}
    return human, len(names) - len(human)


def _live_publication_names(ops: list[dict], entries) -> tuple[dict, int]:
    """Split :func:`live_entry_names` into human names and a detect-only count.

    This compatibility view reports human decisions and the separate count of
    automatic names; publication retains both with their actual provenance.
    """
    return _human_names(live_entry_names(ops, entries))


def publish_live_speakers(
    store,
    recording_id: str,
    *,
    session_dir: Path,
    selection_proof: SelectedSummaryReleaseProof | None = None,
    require_release_proof: bool = False,
):
    """Publish the live journal into the recording document in one mutation.

    Runs only after the ``.active`` marker is released; a read-only or
    conflicted document is refused without raising. Human and detected names
    retain separate provenance; no live name replaces a human entry decision or
    a human cluster name that applies to the line. With a roster
    the automatic member names are written as their own record, and lines the
    owner removed become document deletions (see ``recording_live_publication``),
    so no consumer needs the journal. Journal reads are strict: unavailable
    authority is never partially published. Returns a receipt on commit, None
    for no change or a legacy refusal, and False for refusal when a release
    proof is required. A journal becoming unavailable during currency checking
    raises to the best-effort after-release wrapper.
    """
    from .live_speaker_journal_reads import JournalUnavailable, read_journal_strict
    from .live_speaker_labels import validate_op

    journal = SPEAKER_OPS.at(session_dir)
    try:
        ops, raw, _journal_exists = read_journal_strict(journal, validate_op)
    except JournalUnavailable as exc:
        log.warning("live speaker publication unavailable: %s", exc)
        return False if require_release_proof else None
    from .mic_speaker_defaults import read_session_mic_speaker_default_identity

    configured_default = read_session_mic_speaker_default_identity(Path(session_dir))
    if not ops and configured_default is None and not require_release_proof:
        return None
    journal_sha256 = hashlib.sha256(raw).hexdigest()
    mutation_id = f"live-speakers:{journal_sha256}"
    validate_mutation_id(mutation_id)
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        request_digest = compute_entry_digest(
            {
                "action": LIVE_PUBLICATION_ACTION,
                "recording_id": recording_id,
                "journal_sha256": journal_sha256,
                "source_sha256": doc.source_sha256,
            }
        )
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt
        require_guards(doc, doc.revision, doc.source_sha256)
        if doc.is_read_only or doc.has_conflict:
            log.info("live speaker publication refused: %s", doc.conflict_reason)
            return False if require_release_proof else None
        transcript = [e for e in doc.entries if e.entry_type == "transcript"]
        view = live_journal_view(ops, transcript, session_dir=session_dir)
        names = view.names
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        value = corrections.get(VOICE_KEY, {}).get(
            "value", {"assignments": {}, "entries": {}}
        )
        entries = dict(value["entries"])
        by_id = {e.entry_id: e for e in transcript}
        added = 0
        for entry_id, (name, automatic_name) in names.items():
            if entry_id in view.configured_entries and automatic_name:
                # The session-start setting supplies a fallback display identity;
                # it is not evidence to persist as a detected or human decision.
                continue
            if entries.get(entry_id, {}).get("provenance") == "human":
                continue
            entry = by_id[entry_id]
            cluster = value["assignments"].get(
                scope_key(
                    entry.run_id,
                    entry.segment_id,
                    entry.source,
                    entry.cluster_label or "",
                ),
                {},
            )
            # A human cluster name stays authoritative: it applies to proven
            # members, so a live entry row would shadow it; detected names also
            # yield when membership is unproven.
            if cluster.get("provenance") == "human" and (
                automatic_name or entry.membership_proven
            ):
                continue
            # Unbound roster placeholders remain unresolved, as before.
            if automatic_name and view.attendees and name not in view.attendees:
                continue
            entries[entry_id] = {
                "recording_id": recording_id,
                "source_sha256": doc.source_sha256,
                "run_id": entry.run_id or LIVE_SCOPE_PLACEHOLDER,
                "segment_id": entry.segment_id or LIVE_SCOPE_PLACEHOLDER,
                "cluster_label": entry.cluster_label or LIVE_SCOPE_PLACEHOLDER,
                "remember": False,
                "confirm_whole_entry": True,
                "name": name,
                "provenance": "live_detect" if automatic_name else "human",
                "entry_id": entry_id,
                "source": entry.source,
                "action": LIVE_PUBLICATION_ACTION,
            }
            added += 1
        removed = hide_removed_lines(corrections, transcript, view.excluded)
        automatic = {
            entry_id: name
            for entry_id, (name, auto) in view.names.items()
            if auto and name in view.attendees
        }
        named = view.attendees and set_roster_names(corrections, doc, automatic)
        from .recording_document_metadata import PARTICIPANTS_KEY

        participants_changed = bool(doc.participant_metadata) and (
            corrections.get(PARTICIPANTS_KEY, {}).get("value")
            != doc.participant_metadata
        )
        if participants_changed:
            corrections[PARTICIPANTS_KEY] = metadata_correction(
                doc.participant_metadata
            )
        changed = bool(added or removed or named or participants_changed)
        if added:
            corrections[VOICE_KEY] = metadata_correction(
                {"assignments": dict(value["assignments"]), "entries": entries}
            )
        currency_changed = keep_selected_summary_current(
            corrections,
            doc,
            session,
            release_proof=selection_proof,
            require_release_proof=require_release_proof,
        )
        if not (changed or currency_changed):
            return None
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            LIVE_PUBLICATION_ACTION,
        )


def publish_live_speakers_after_release(
    session_dir: Path,
    store=None,
    *,
    selection_proof: SelectedSummaryReleaseProof | None = None,
    require_release_proof: bool = False,
) -> bool:
    """Publish after release without raising.

    True means committed, already applied, or nothing to do; False means the
    release is unproven or publication was refused or failed.
    """
    try:
        session_dir = Path(session_dir)
        from .recording_live_publication import active_marker_present

        if active_marker_present(session_dir):
            return False
        root = getattr(store, "recordings_root", None)
        if store is None or root != session_dir.parent.resolve():
            from .recording_document_store import RecordingDocumentStore

            store = RecordingDocumentStore(session_dir.parent)
        result = publish_live_speakers(
            store,
            session_dir.name,
            session_dir=session_dir,
            selection_proof=selection_proof,
            require_release_proof=require_release_proof,
        )
        return result is not False
    except Exception as exc:
        log.warning("live speaker publication failed for %s: %s", session_dir, exc)
        return False
