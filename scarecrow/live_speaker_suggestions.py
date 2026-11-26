"""Read-only saved-voice suggestions bound to current detector evidence."""

from __future__ import annotations

import hashlib
import logging
import math
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from scarecrow.live_source_entries import current_source_entries
from scarecrow.live_speaker_journal_view import session_fold
from scarecrow.live_speaker_labels import journal_transaction, read_ops, speaker_entries
from scarecrow.live_speaker_names import named_speaker
from scarecrow.live_speaker_roster import current_members
from scarecrow.mic_speaker_defaults import (
    canonical_speaker_name,
    is_generic_speaker_name,
)

if TYPE_CHECKING:
    from scarecrow.live_speaker_open_set import _Session

log = logging.getLogger("scarecrow.live_speaker_detection")

# One bounded candidate list backs the popover's direct choices. Saved names are
# a separate manual group and never repeat a name shown as a suggestion.
MAX_SUGGESTIONS = 3
MAX_SAVED_NAMES = 200
MAX_SUGGESTION_NAME_LENGTH = 80
NEAR_TIE = 1e-6

SUGGESTION_OK = "ok"
SUGGESTION_NO_EVIDENCE = "no_evidence"
SUGGESTION_AMBIGUOUS = "ambiguous"
SUGGESTION_LIBRARY_UNAVAILABLE = "library_unavailable"
SUGGESTION_MODEL_MISMATCH = "model_mismatch"
SUGGESTION_DETECTION_UNAVAILABLE = "detection_unavailable"
SUGGESTION_STALE = "stale"


class _LibrarySnapshot(NamedTuple):
    """One immutable, atomically published view of the library latch."""

    library: object | None
    metadata: object | None
    fingerprint: str
    status: str


def _display_name(value: object) -> str | None:
    """A bounded display name, or None when it cannot be a speaker name."""
    if not isinstance(value, str):
        return None
    display = " ".join(value.split())
    if canonical_speaker_name(display) is None or is_generic_speaker_name(display):
        return None
    return display


def _name_key(value: object) -> str:
    """The normalized comparison key of a name, or an empty string."""
    return canonical_speaker_name(value) or ""


def _cluster_key(source: str, kind: str, identity: str) -> str:
    """An opaque identity for a cluster that survives centroid adaptation."""
    digest = hashlib.sha256(f"{kind}:{source}:{identity}".encode())
    return digest.hexdigest()[:32]


def _library_fingerprint(path: object) -> str:
    """Fingerprint both match data and the people catalog that names it."""
    if not isinstance(path, (str, Path)):
        return "unloaded"
    library_path = Path(path)
    try:
        library_info = library_path.stat()
    except OSError:
        return "missing"
    try:
        people_info = library_path.parent.joinpath("speaker_identities.json").stat()
        people_signature = (
            f"{people_info.st_mtime_ns}:{people_info.st_size}:{people_info.st_ino}"
        )
    except OSError:
        people_signature = "no-people-catalog"
    library_signature = (
        f"{library_info.st_mtime_ns}:{library_info.st_size}:{library_info.st_ino}"
    )
    digest = hashlib.sha256(f"{library_signature}:{people_signature}".encode())
    return digest.hexdigest()[:32]


def _suggestion_reply(
    entry_id: str,
    source: str | None,
    status: str,
    *,
    cluster_key: str = "",
    fingerprint: str = "unloaded",
    suggestions: list[dict[str, object]] | None = None,
    saved_names: list[dict[str, object]] | None = None,
    reason: str | None = None,
) -> dict[str, object]:
    """The bounded, content-free status envelope shared by every outcome."""
    reply: dict[str, object] = {
        "entry_id": entry_id,
        "source": source,
        "status": status,
        "cluster_key": cluster_key or None,
        "library_fingerprint": fingerprint,
        "suggestions": suggestions or [],
        "saved_names": saved_names or [],
    }
    if reason:
        reply["reason"] = reason
    return reply


class SpeakerSuggestions:
    def _library_for_suggestions(self, state: _Session):
        """Return an immutable library snapshot, reloading it if its file changed.

        Detection's latch keeps the library it first loaded. A popover open or
        explicit refresh compares the file's current identity with the loaded
        one, and only a change invalidates that latch (and reloads these
        read-only matches). The same instance still serves automatic naming.
        The lock serializes reloads; detection keeps reading the previous
        immutable snapshot until the new one is published. This never uses the
        session journal lock.
        """
        with state.library_lock:
            snapshot = state.library_snapshot
            was_loaded = snapshot is not None
            if snapshot is None:
                snapshot = self._load_library_locked(state)
            path = getattr(snapshot.metadata, "_path", None)
            fingerprint = _library_fingerprint(path)
            if fingerprint != snapshot.fingerprint or (
                snapshot.metadata is None and was_loaded
            ):
                # A loader failure has no path whose identity can be compared.
                # Retry on a later popup instead of latching failure forever.
                snapshot = self._load_library_locked(state)
            return snapshot

    @staticmethod
    def _saved_names(
        library, folded, excluded: set[str]
    ) -> tuple[list[dict[str, object]], bool]:
        """Readable saved names as manual choices, minus suggestion names.

        Returns the bounded list and whether normalization found two saved
        names that compare equally (an ambiguous library, shown to the owner).
        """
        try:
            counts = library.stats().get("samples_per_speaker", {})
        except Exception:
            log.debug("Live speaker library names failed", exc_info=True)
            return [], False
        ordered = sorted(
            (
                (name, count)
                for name, count in counts.items()
                if isinstance(name, str) and isinstance(count, int) and count > 0
            ),
            key=lambda item: (item[0].casefold(), item[0]),
        )
        lib_path = getattr(library, "_path", None)
        root = lib_path.parent if lib_path else None
        from .speaker_identity_projection import (
            load_identity_catalog,
            project_saved_names,
        )

        catalog = load_identity_catalog(root)
        names, ambiguous = project_saved_names(
            ordered,
            recordings_root=root,
            catalog=catalog,
            excluded_keys=excluded,
            max_count=MAX_SAVED_NAMES,
        )
        saved = []
        for item in names:
            display = _display_name(item.get("name"))
            if display is None or len(display) > MAX_SUGGESTION_NAME_LENGTH:
                continue
            speaker = dict(item)
            speaker["name"] = display
            speaker["speaker_id"] = named_speaker(folded, display)
            saved.append(speaker)
        return saved, ambiguous

    @staticmethod
    def _entry_centroid(
        state: _Session, entry_id: str, source: str, *, roster_active: bool
    ) -> np.ndarray | None:
        """The turn's current confirmed cluster or provisional centroid."""
        if roster_active:
            if state.roster is None:
                return None
            cached = state.roster.vectors.get(entry_id)
            if cached is None or cached.source != source or not cached.reliable:
                return None
            cluster = next(
                (
                    item
                    for item in state.roster.clusters.get(source, ())
                    if item.key == cached.cluster
                ),
                None,
            )
            return cluster.centroid if cluster is not None else None
        cluster = state.entry_clusters.get(entry_id)
        if cluster is not None:
            return cluster.centroid
        for voice in state.provisional.sources.get(source, ()):
            if entry_id in voice.entries:
                return voice.centroid
        return None

    @staticmethod
    def _entry_cluster_key(
        state, entry_id: str, source: str, *, roster_active: bool
    ) -> str:
        """Bind the reply to stable membership identity, not its moving centroid."""
        if roster_active and state.roster is not None:
            cached = state.roster.vectors.get(entry_id)
            if cached is not None and cached.source == source and cached.reliable:
                return _cluster_key(source, "roster", cached.cluster)
        cluster = state.entry_clusters.get(entry_id)
        if cluster is not None:
            anchor = cluster.anchor_entry_id or next(
                (
                    member
                    for member, candidate in state.entry_clusters.items()
                    if candidate is cluster
                ),
                entry_id,
            )
            return _cluster_key(source, "open", anchor)
        for voice in state.provisional.sources.get(source, ()):
            if entry_id in voice.entries:
                anchor = voice.entries[0] if voice.entries else entry_id
                return _cluster_key(source, "provisional", anchor)
        return _cluster_key(source, "entry", entry_id)

    def validate_suggestion_binding(
        self,
        state,
        *,
        session_id,
        entry_id,
        source,
        cluster_key,
        library_fingerprint,
    ) -> None:
        """Reject a saved-name action unless its live evidence still matches.

        The caller holds the session journal transaction while this method
        validates the current entry and checks the library file identity. It
        never reloads the library under that lock.
        """
        if (
            not self._current(state)
            or str(state.session_dir) != session_id
            or not state.session_dir.is_dir()
        ):
            raise ValueError("The recording changed; refresh saved voice names.")
        actual_source = state.entry_sources.get(entry_id)
        if actual_source is None or actual_source != source:
            raise ValueError(
                "This turn's voice source changed; refresh saved voice names."
            )
        ops, _skipped = read_ops(state.session_dir)
        roster_active = bool(current_members(ops))
        centroid = self._entry_centroid(
            state, entry_id, source, roster_active=roster_active
        )
        actual_cluster = (
            self._entry_cluster_key(
                state, entry_id, source, roster_active=roster_active
            )
            if centroid is not None
            else None
        )
        snapshot = state.library_snapshot
        loaded_fingerprint = snapshot.fingerprint if snapshot else "unloaded"
        actual_fingerprint = _library_fingerprint(
            getattr(snapshot.metadata, "_path", None) if snapshot else None
        )
        if (
            actual_cluster != cluster_key
            or loaded_fingerprint != library_fingerprint
            or actual_fingerprint != library_fingerprint
        ):
            raise ValueError("Saved voice names changed; refresh before choosing one.")

    def validate_current_suggestion_binding(
        self,
        session_path: Path,
        *,
        session_id: str,
        entry_id: str,
        source: str,
        cluster_key: str | None,
        library_fingerprint: str,
    ) -> None:
        """Validate a bound saved-name action for the current detector session."""
        with self._lock:
            state = self._session
        if state is None or state.session_dir.resolve() != session_path.resolve():
            raise ValueError("The recording changed; refresh saved voice names.")
        self.validate_suggestion_binding(
            state,
            session_id=session_id,
            entry_id=entry_id,
            source=source,
            cluster_key=cluster_key,
            library_fingerprint=library_fingerprint,
        )

    def suggestions_for(
        self,
        state: _Session,
        entry_id: str,
        source: str | None = None,
        *,
        refresh: bool = False,
        expected_cluster_key: str | None = None,
        expected_library_fingerprint: str | None = None,
    ) -> dict[str, object]:
        """Read-only saved-voice suggestions for one current turn.

        The match uses the turn's live cluster centroid and the production
        library, never a per-turn stored embedding. The journal lock protects
        only the evidence snapshot; library loading and matching happen after
        it is released so popover requests do not stall journal writers.
        """
        if not self._current(state):
            return _suggestion_reply(
                entry_id, source, SUGGESTION_STALE, reason="session_ended"
            )
        library_snapshot = self._library_for_suggestions(state)
        library = library_snapshot.library
        names_library = library_snapshot.metadata
        fingerprint = library_snapshot.fingerprint
        library_status = library_snapshot.status
        with journal_transaction(state.session_dir):
            if not self._current(state):
                return _suggestion_reply(
                    entry_id, source, SUGGESTION_STALE, reason="session_ended"
                )
            actual_source = state.entry_sources.get(entry_id)
            if actual_source is None:
                return _suggestion_reply(
                    entry_id, source, SUGGESTION_STALE, reason="unknown_turn"
                )
            if source is not None and source != actual_source:
                return _suggestion_reply(
                    entry_id, actual_source, SUGGESTION_STALE, reason="source_changed"
                )
            source = actual_source
            ops, _skipped = read_ops(state.session_dir)
            roster_active = bool(current_members(ops))
            centroid = self._entry_centroid(
                state, entry_id, source, roster_active=roster_active
            )
            if centroid is not None:
                centroid = np.asarray(centroid, dtype=np.float64).copy()
            cluster_key = (
                self._entry_cluster_key(
                    state, entry_id, source, roster_active=roster_active
                )
                if centroid is not None
                else ""
            )
            has_binding = expected_library_fingerprint is not None
            cluster_changed = (expected_cluster_key or None) != (cluster_key or None)
            if (
                not refresh
                and has_binding
                and (cluster_changed or expected_library_fingerprint != fingerprint)
            ):
                return _suggestion_reply(
                    entry_id,
                    source,
                    SUGGESTION_STALE,
                    cluster_key=cluster_key,
                    fingerprint=fingerprint,
                    reason="binding_changed",
                )
            entries = speaker_entries(current_source_entries(state.session_dir))
        folded = session_fold(state.session_dir, ops, entries)
        if library is None:
            saved: list[dict[str, object]] = []
            if (
                library_status == SUGGESTION_MODEL_MISMATCH
                and names_library is not None
                and getattr(names_library, "available", False)
            ):
                saved, _ambiguous = self._saved_names(names_library, folded, set())
            return _suggestion_reply(
                entry_id,
                source,
                library_status
                if library_status
                in {SUGGESTION_LIBRARY_UNAVAILABLE, SUGGESTION_MODEL_MISMATCH}
                else SUGGESTION_LIBRARY_UNAVAILABLE,
                cluster_key=cluster_key,
                fingerprint=fingerprint,
                saved_names=saved,
                reason=library_status,
            )
        if centroid is None:
            saved, ambiguous = self._saved_names(library, folded, set())
            return _suggestion_reply(
                entry_id,
                source,
                SUGGESTION_AMBIGUOUS if ambiguous else SUGGESTION_NO_EVIDENCE,
                cluster_key=cluster_key,
                fingerprint=fingerprint,
                saved_names=saved,
                reason=None if ambiguous else "no_voice_cluster",
            )
        identity_catalog = None
        lib_path = getattr(library, "_path", None)
        root = lib_path.parent if lib_path else None
        if root is not None:
            from .speaker_identity_projection import load_identity_catalog

            identity_catalog = load_identity_catalog(root)
        try:
            matches = library.match(centroid)
            from .speaker_identity_projection import project_speaker_matches

            matches = project_speaker_matches(
                matches,
                recordings_root=root,
                catalog=identity_catalog,
            )
        except Exception:
            log.debug("Live speaker suggestion match failed", exc_info=True)
            matches = []
        unique_matches = []
        seen_match_names: set[str] = set()
        duplicate_match_names = False
        for match in matches:
            name = _display_name(getattr(match, "name", None))
            tier = str(getattr(match, "tier", ""))
            if (
                name is None
                or len(name) > MAX_SUGGESTION_NAME_LENGTH
                or tier not in {"high", "low"}
            ):
                continue
            key = _name_key(name)
            if not key:
                continue
            if key in seen_match_names:
                duplicate_match_names = True
                continue
            seen_match_names.add(key)
            try:
                score = float(match.score)
            except (AttributeError, TypeError, ValueError):
                continue
            if math.isfinite(score):
                unique_matches.append((match, name, tier, score))
        suggestions = [
            {
                "name": name,
                "score": round(min(1.0, max(0.0, score)), 4),
                "tier": tier,
                "speaker_id": named_speaker(folded, name),
                "person_id": getattr(m, "person_id", None),
                "member_id": getattr(m, "member_id", None),
                "source": getattr(m, "source", "known_speakers"),
            }
            for m, name, tier, score in unique_matches[:MAX_SUGGESTIONS]
        ]
        eligible_matches = [item[0] for item in unique_matches]
        ambiguous = duplicate_match_names
        if len(eligible_matches) > 1:
            with suppress(AttributeError, TypeError, ValueError):
                ambiguous = ambiguous or (
                    abs(
                        float(eligible_matches[0].score)
                        - float(eligible_matches[1].score)
                    )
                    <= NEAR_TIE
                )
        excluded = {_name_key(item["name"]) for item in suggestions}
        saved, duplicate_names = self._saved_names(library, folded, excluded)
        status = SUGGESTION_OK
        if ambiguous or duplicate_match_names or duplicate_names:
            status = SUGGESTION_AMBIGUOUS
        return _suggestion_reply(
            entry_id,
            source,
            status,
            cluster_key=cluster_key,
            fingerprint=fingerprint,
            suggestions=suggestions,
            saved_names=saved,
            reason="close_match" if status == SUGGESTION_AMBIGUOUS else None,
        )

    def session_suggestions(
        self,
        entry_id: str,
        source: str | None = None,
        *,
        refresh: bool = False,
        expected_cluster_key: str | None = None,
        expected_library_fingerprint: str | None = None,
    ) -> dict[str, object] | None:
        """``suggestions_for`` of the current session, or None when none is live."""
        with self._lock:
            state = self._session
        if state is None:
            return None
        return self.suggestions_for(
            state,
            entry_id,
            source,
            refresh=refresh,
            expected_cluster_key=expected_cluster_key,
            expected_library_fingerprint=expected_library_fingerprint,
        )
