"""Open-set live speaker detection: online voice clusters and ``detect`` ops.

Split out of ``live_speaker_detection``. :class:`OpenSetDetection` holds the
open-set half of :class:`~scarecrow.live_speaker_detection.LiveSpeakerDetector`:
matching a turn's vector against per-source clusters, corroborating unmatched
voices through the provisional pool, naming them from the owner library, and
journaling the resulting ``detect`` op (plus any backfill) in one transaction.
Human ops always win over detection (INV-7).
"""

from __future__ import annotations

import copy
import hashlib
import logging
import queue
import threading
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from scarecrow.live_speaker_changes import unit
from scarecrow.live_speaker_journal_view import read_facts
from scarecrow.live_speaker_labels import (
    append_backfill,
    append_op,
    journal_transaction,
)
from scarecrow.live_speaker_provisional import (
    PROVISIONAL_MATCH_THRESHOLD,
    ProvisionalPool,
    human_voice_speaker,
)
from scarecrow.live_speaker_roster_detection import (
    RosterState,
    hidden_entries,
    is_removed,
)
from scarecrow.live_speaker_suggestions import (
    SUGGESTION_LIBRARY_UNAVAILABLE,
    SUGGESTION_MODEL_MISMATCH,
    SUGGESTION_OK,
    SpeakerSuggestions,
    _library_fingerprint,
    _LibrarySnapshot,
)
from scarecrow.mic_speaker_defaults import select_library_name
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.speaker_library.primitives import EMBEDDING_MODEL_ID

# Keep the detector's logger name so log filters and capture analysis that key
# on ``scarecrow.live_speaker_detection`` still see these records.
log = logging.getLogger("scarecrow.live_speaker_detection")

MAX_CLUSTERS_PER_SOURCE = 16


def _uses_roster_mode(
    members, source: str, mic_defaults: tuple[str, ...], mic_identity=None
) -> bool:
    """Keep a Mic-only soft preference from borrowing a SYS-only closed roster."""
    source_has_member = any(member["home"] in (source, "any") for member in members)
    if source == "mic" and (mic_defaults or mic_identity) and not source_has_member:
        return False
    return bool(members)


@dataclass
class _Cluster:
    centroid: np.ndarray
    count: int = 1
    speaker_id: str | None = None
    anchor_entry_id: str | None = None


@dataclass
class _Session:
    session_dir: Path
    jobs: queue.Queue
    clusters: dict[str, list[_Cluster]] = field(default_factory=dict)
    provisional: ProvisionalPool = field(default_factory=ProvisionalPool)
    entry_sources: dict[str, str] = field(default_factory=dict)
    entry_clusters: dict[str, _Cluster] = field(default_factory=dict)
    name_speakers: dict[str, str] = field(default_factory=dict)
    library: object | None = None
    library_metadata: object | None = None
    library_loaded: bool = False
    library_status: str = "unloaded"
    library_fingerprint: str | None = None
    library_snapshot: _LibrarySnapshot | None = None
    library_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    failed: bool = False
    embed_failures: int = 0  # turns skipped after an error, see MAX_EMBED_FAILURES
    embedder: object | None = None  # the one this session's turns last used
    roster: RosterState | None = None  # closed-set classifier state
    job_ids: list[str] = field(default_factory=list)  # in-flight job's line ids
    covered: set[str] = field(default_factory=set)  # those with a detect op
    lost: Counter = field(default_factory=Counter)  # work lost to invalidation
    mic_speaker_defaults: tuple[str, ...] = ()
    mic_speaker_default_identity: str | None = None


class OpenSetDetection(SpeakerSuggestions):
    """Open-set detection methods mixed into ``LiveSpeakerDetector``.

    The host class provides ``_current(state)``, ``_on_notice``,
    ``_library_loader``, ``_cluster_threshold`` and ``_change_threshold``.
    """

    def _emit_detect(
        self, state, entry_id, source, vector, *, parent=None, short=False
    ) -> None:
        """Journal one unmatched or matched vector; ``short`` marks a fragment."""
        if not self._current(state):
            return
        state.entry_sources[entry_id] = source
        rollback = None
        admitted = False

        def restore_unpublished():
            if rollback is None or admitted:
                return
            clusters, fields, provisional = rollback
            state.clusters = clusters
            state.provisional = provisional
            for cluster, centroid, count, speaker_id in fields:
                cluster.centroid, cluster.count, cluster.speaker_id = (
                    centroid,
                    count,
                    speaker_id,
                )

        try:
            with journal_transaction(state.session_dir) as transaction:
                # The scans below read only human ops; detections are most ops.
                facts = read_facts(state.session_dir)
                ops, canon = facts.human, facts.canon
                self._learn_from_humans(state, ops, canon)
                # Snapshot only bounded voice/provisional state, not turn history.
                rollback = (
                    {key: list(value) for key, value in state.clusters.items()},
                    [
                        (c, c.centroid.copy(), c.count, c.speaker_id)
                        for values in state.clusters.values()
                        for c in values
                    ],
                    copy.deepcopy(state.provisional),
                )
                clusters = state.clusters.setdefault(source, [])
                cluster, confidence = self._assign(state, source, vector)
                voice = None
                new_cluster = False
                promotion = False
                provisional = False
                backfill: list[str] = []
                name = None

                if cluster is None and len(clusters) < MAX_CLUSTERS_PER_SOURCE:
                    # Preserve the existing owner-library fast path: a high-tier
                    # match is independent identity evidence, not novelty guesswork.
                    library_candidate = _Cluster(vector, anchor_entry_id=entry_id)
                    library_name = self._library_name(
                        state, library_candidate, source, established=False
                    )
                    if library_name:
                        name = library_name
                        library_candidate.speaker_id = state.name_speakers.get(name)
                        cluster = library_candidate
                        confidence = 1.0
                        new_cluster = True

                if cluster is None:
                    evidence_parent = str(parent or entry_id)
                    voice, stable, confirmed, confidence = state.provisional.observe(
                        source,
                        evidence_parent,
                        entry_id,
                        vector,
                        PROVISIONAL_MATCH_THRESHOLD,
                        short=short,
                        confirmed_score=confidence,
                    )
                    if voice is None or not stable:
                        # Unmatched overflow remains unique and assignment-only.
                        speaker_id = (
                            "ls:unknown:"
                            + hashlib.sha256(entry_id.encode()).hexdigest()[:20]
                        )
                    else:  # a human assign on any line of the voice names it
                        speaker_id = human_voice_speaker(voice.entries, ops)
                        speaker_id = speaker_id or voice.speaker_id
                        promotion = (
                            confirmed and len(clusters) < MAX_CLUSTERS_PER_SOURCE
                        )
                        provisional = stable and not promotion
                        if promotion:
                            cluster = _Cluster(
                                voice.centroid,
                                speaker_id=speaker_id,
                                anchor_entry_id=(
                                    voice.entries[0] if voice.entries else entry_id
                                ),
                            )
                            name = self._library_name(state, cluster, source)
                            speaker_id = speaker_id or state.name_speakers.get(
                                name or ""
                            )
                            cluster.speaker_id = speaker_id
                            new_cluster = True
                            backfill = [
                                earlier
                                for earlier in voice.entries
                                if earlier not in voice.published_entries
                                and earlier not in voice.suppressed_entries
                            ]
                        elif stable:
                            backfill = [
                                earlier
                                for earlier in voice.entries
                                if earlier not in voice.published_entries
                                and earlier not in voice.suppressed_entries
                            ]
                else:
                    speaker_id = cluster.speaker_id

                if cluster is not None:
                    speaker_id = speaker_id or cluster.speaker_id
                    if not name:
                        name = self._library_name(state, cluster, source)
                    speaker_id = speaker_id or state.name_speakers.get(name or "")
                if speaker_id is not None:
                    speaker_id = canon(speaker_id)
                human = self._human_speaker(state, ops, source)
                if (
                    human is not None
                    and speaker_id != canon(human)
                    and confidence < self._change_threshold
                ):
                    if voice is not None and entry_id in voice.entries:
                        voice.suppressed_entries.add(entry_id)
                    return
                op = {
                    "op": "detect",
                    "entry_id": entry_id,
                    "confidence": round(min(1.0, max(0.0, confidence)), 4),
                }
                if speaker_id is not None:
                    op["speaker_id"] = speaker_id
                if name:
                    op["name"] = name
                if provisional:
                    op["provisional"] = True
                elif promotion:
                    op["promotion"] = True
                roster_members = list(facts.members)
                open_source = bool(roster_members) and not _uses_roster_mode(
                    roster_members,
                    source,
                    state.mic_speaker_defaults,
                    state.mic_speaker_default_identity,
                )
                if open_source:
                    op["open_source"] = True
                if not self._current(state):
                    restore_unpublished()
                    return
                written = append_op(
                    state.session_dir,
                    op,
                    entries=list(state.entry_sources.items()),
                    create_new=speaker_id is None,
                    transaction=transaction,
                )
                admitted = True
                state.covered.add(entry_id)
                speaker_id = str(written["speaker_id"])
                if cluster is not None:
                    if new_cluster:
                        clusters.append(cluster)
                    cluster.speaker_id = speaker_id
                    if not provisional:
                        state.entry_clusters[entry_id] = cluster
                if voice is not None and stable:
                    voice.speaker_id = speaker_id
                    if entry_id in voice.entries:
                        voice.published_entries.add(entry_id)
                    if promotion:
                        state.provisional.remove(source, voice)
                        for candidate_entry in voice.entries:
                            state.entry_clusters[candidate_entry] = cluster
                if name:
                    state.name_speakers.setdefault(name, speaker_id)
                partial_backfill = False
                backfill = [earlier for earlier in backfill if earlier != entry_id]
                kind = "promotion" if promotion else "provisional"
                base = {
                    k: v for k, v in op.items() if k not in ("provisional", "promotion")
                }
                results = append_backfill(
                    state.session_dir,
                    [
                        {**base, "entry_id": e, "speaker_id": speaker_id, kind: True}
                        for e in backfill
                    ],
                    entries=list(state.entry_sources.items()),
                    transaction=transaction,
                )
                for earlier, result in zip(backfill, results, strict=True):
                    if isinstance(result, RecordingDocumentError):
                        partial_backfill = True
                        log.warning(
                            "Live speaker backfill source validation rejected (%s)",
                            type(result).__name__,
                        )
                        continue
                    if voice is not None:
                        # A refused op is obsolete split membership: never resurrected.
                        voice.published_entries.add(earlier)
                    if cluster is not None and isinstance(result, dict):
                        state.entry_clusters[earlier] = cluster
            if partial_backfill and self._on_notice is not None:
                try:
                    self._on_notice(
                        "Speaker detected; some earlier turns could not be updated "
                        "because transcript evidence was unavailable."
                    )
                except Exception:
                    log.debug(
                        "Live speaker partial-backfill notice failed", exc_info=True
                    )
        except RecordingDocumentError as exc:
            restore_unpublished()
            log.warning(
                "Live speaker evidence deferred: source validation unavailable (%s)",
                type(exc).__name__,
            )
            self._evidence_notice()
        except ValueError:
            restore_unpublished()
            log.debug("Live speaker evidence admission rejected")
        except OSError:
            restore_unpublished()
            if not state.session_dir.is_dir():
                return
            raise

    def _evidence_notice(self) -> None:
        """Tell the owner that speaker evidence could not be journaled."""
        if self._on_notice is None:
            return
        try:
            self._on_notice(
                "Speaker evidence unavailable: transcript source could not "
                "be validated; recording continues."
            )
        except Exception:
            log.debug("Live speaker evidence notice failed", exc_info=True)

    def _assign(self, state: _Session, source: str, vector: np.ndarray):
        """Match confirmed clusters; unmatched vectors need corroboration."""
        clusters = state.clusters.setdefault(source, [])
        sims = [float(np.dot(c.centroid, vector)) for c in clusters]
        best = int(np.argmax(sims)) if sims else -1
        if best >= 0 and sims[best] >= self._cluster_threshold:
            cluster = clusters[best]
            if sims[best] >= self._change_threshold:
                merged = unit(cluster.centroid * cluster.count + vector)
                if merged is not None:
                    cluster.centroid, cluster.count = merged, cluster.count + 1
            return cluster, sims[best]
        return None, max(0.0, sims[best]) if best >= 0 else 0.0

    @staticmethod
    def _learn_from_humans(state: _Session, ops, canon) -> None:
        """A human assign of a detected entry rebinds that entry's cluster.

        An assign on a removed (excluded) line teaches nothing.
        """
        hidden = hidden_entries(ops)
        for op in ops:
            if op.get("op") == "assign" and not is_removed(hidden, str(op["entry_id"])):
                cluster = state.entry_clusters.get(str(op.get("entry_id")))
                if cluster is not None:
                    cluster.speaker_id = str(op["speaker_id"])
        for cluster in (c for cs in state.clusters.values() for c in cs):
            if cluster.speaker_id is not None:
                cluster.speaker_id = canon(cluster.speaker_id)

    @staticmethod
    def _human_speaker(state: _Session, ops, source: str) -> str | None:
        hidden = hidden_entries(ops)
        for op in reversed(ops):
            entry = str(op.get("entry_id"))
            if (
                op.get("op") == "assign"
                and state.entry_sources.get(entry) == source
                and not is_removed(hidden, entry)
            ):
                return str(op["speaker_id"])
        return None

    def _usable_library(self, state: _Session):
        """The owner library once loaded when it fits the embedding model."""
        snapshot = state.library_snapshot
        if snapshot is not None:
            return snapshot.library
        with state.library_lock:
            snapshot = state.library_snapshot
            if snapshot is None:
                snapshot = self._load_library_locked(state)
            return snapshot.library

    def _load_library_locked(self, state: _Session) -> _LibrarySnapshot:
        """Load and atomically publish one complete library snapshot."""
        try:
            library = self._library_loader()
        except Exception:
            log.debug("Live speaker library load failed", exc_info=True)
            library = None
        fingerprint = "unloaded"
        try:
            fingerprint = _library_fingerprint(getattr(library, "_path", None))
            if library is None or not library.available:
                status = SUGGESTION_LIBRARY_UNAVAILABLE
            elif (
                not library.model_matches()
                or library.embedding_model != EMBEDDING_MODEL_ID
            ):
                status = SUGGESTION_MODEL_MISMATCH
            else:
                status = SUGGESTION_OK
        except Exception:
            log.debug("Live speaker library status check failed", exc_info=True)
            status = SUGGESTION_LIBRARY_UNAVAILABLE
        snapshot = _LibrarySnapshot(
            library if status == SUGGESTION_OK else None,
            library,
            fingerprint,
            status,
        )
        state.library_metadata = snapshot.metadata
        state.library_fingerprint = snapshot.fingerprint
        state.library_status = snapshot.status
        state.library = snapshot.library
        state.library_loaded = True
        state.library_snapshot = snapshot
        return snapshot

    def _library_name(
        self,
        state: _Session,
        cluster: _Cluster,
        source: str,
        *,
        established: bool = True,
    ) -> str | None:
        """Owner-library name for the centroid.

        A ``high`` tier match always names it. A voice built from several lines
        (``established``) may also be named by a clearly leading ``low``-tier
        match; a single first-sight embedding may not.
        """
        try:
            library = self._usable_library(state)
            if library is None:
                return None
            matches = library.match(cluster.centroid)
            from .speaker_identity_projection import project_speaker_matches

            path = getattr(library, "_path", None)
            matches = project_speaker_matches(
                matches,
                recordings_root=path.parent if path is not None else None,
            )
        except Exception:
            log.debug("Live speaker library naming failed", exc_info=True)
            return None
        preferences = (
            state.mic_speaker_defaults
            if source == "mic" and cluster.speaker_id is None
            else ()
        )
        return select_library_name(matches, preferences, allow_possible=established)
