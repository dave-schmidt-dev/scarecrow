"""SpeakerLibrary: construction, thresholds, and small housekeeping."""

from __future__ import annotations

import copy
import math
from collections.abc import Callable
from pathlib import Path

import numpy as np

from .identities import IdentityMixin, legacy_reference
from .matching import MatchMixin
from .persistence import LibraryUnavailableError, PersistenceMixin
from .primitives import (
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    AdmitResult,
    Match,
    SampleMeta,
    T,
    _count_person_samples,
    _library_lock,
    _make_sample_id,
    log,
)

# ---------------------------------------------------------------------------
# SpeakerLibrary
# ---------------------------------------------------------------------------


class SpeakerLibrary(PersistenceMixin, IdentityMixin, MatchMixin):
    """Persistent voice fingerprint library with explicit admission limits.

    Backed by a single versioned JSON file at *path*.  All mutating operations
    (admit, evict, prune, set_thresholds) are in-memory until :meth:`save` is
    called.

    The library is "model-coupled": if the ``current_model`` passed to
    :meth:`load` differs from the ``embedding_model`` stored in the file,
    :meth:`model_matches` returns ``False`` and :meth:`match` returns an empty
    list with a warning rather than producing misleading scores.
    """

    def __init__(
        self,
        path: Path,
        embedding_model: str,
        t_high: float,
        t_low: float,
        speakers: dict[str, list[dict]],
        model_matches: bool,
    ) -> None:
        """Low-level constructor — use :meth:`load` instead.

        Args:
            path: Filesystem path of this library file.
            embedding_model: Model ID recorded in the file.
            t_high: High-confidence threshold.
            t_low: Low-confidence threshold.
            speakers: Raw speaker dict (name → list of sample dicts).
            model_matches: Whether *embedding_model* matches the current model.
        """
        self._schema_version = 1
        self._identities: dict[str, dict] = {}
        self._references: dict[str, dict] = {}
        self._migration: dict = {}
        self._loaded_data: dict | None = None
        self._unavailable_reason: str | None = None
        self._path = path
        self._embedding_model = embedding_model
        self._t_high = t_high
        self._t_low = t_low
        self._speakers: dict[str, list[dict]] = speakers
        self._model_matches_flag = model_matches

    def commit(self, operation: Callable[[SpeakerLibrary], T]) -> T:
        """Reload-mutate-save the on-disk library under an exclusive flock.

        Guards against the classic load-early/save-late race: a caller does
        ``lib = SpeakerLibrary.load(path)``, runs a long *interactive* review,
        then wants to mutate and persist. If two such callers overlap, the
        last ``save()`` clobbers whatever the other admitted, because each
        started from a copy loaded before the other's save.

        ``commit`` fixes this by taking the lock, discarding the caller's
        (possibly stale) in-memory copy, re-loading the CURRENT on-disk state
        into a fresh instance, applying *operation* to that fresh instance
        (a value-level ``admit``/``evict`` call, not a re-run of any
        interactive prompt), saving, and releasing. The lock is held only for
        reload -> mutate -> save -- a few milliseconds -- and must NEVER be
        held across a user-facing prompt; finish the interactive review
        *before* calling this method.

        After saving, ``self`` adopts the fresh instance's state so it is no
        longer stale relative to what was just written.

        Args:
            operation: Callable invoked with a freshly-loaded
                :class:`SpeakerLibrary` reflecting current on-disk state. May
                mutate it in place (e.g. call ``.admit(...)``) and return a
                result of any type.

        Returns:
            Whatever *operation* returned.

        Raises:
            OSError: Propagated from :meth:`save` if the parent directory is
                not writable. Left uncaught -- callers already handle it.
        """
        self.require_available()
        try:
            from scarecrow.voice_reference_lifecycle_storage import store_guard

            with store_guard(self._path.parent, create=True), _library_lock(self._path):
                # The root guard serializes People and managed-voice writers;
                # retain the library lock for legacy writers that only lock this
                # file. Avoid creating absent source lock files on a plain commit.
                fresh = SpeakerLibrary.load(
                    self._path, current_model=EMBEDDING_MODEL_ID
                )
                fresh.require_available()
                # Admission may map several confirmed lines to People members.
                # Let that operation share one fresh, revision-consistent
                # catalog instead of rereading each source library per line.
                fresh._cache_identity_admission_catalog = True
                fresh._identity_admission_catalog_loaded = False
                try:
                    result = operation(fresh)
                finally:
                    del fresh._cache_identity_admission_catalog
                    fresh.__dict__.pop("_identity_admission_catalog_loaded", None)
                    fresh.__dict__.pop("_identity_admission_catalog", None)
                fresh._save_lock_held = True
                try:
                    fresh.save()
                finally:
                    fresh._save_lock_held = False
        except LibraryUnavailableError as exc:
            self._unavailable_reason = str(exc)
            self._model_matches_flag = False
            log.warning("SpeakerLibrary.commit unavailable/read-only: %s", exc)
            raise

        # Adopt the fresh (now-persisted) state so `self` isn't stale.
        self._schema_version = fresh._schema_version
        self._identities = fresh._identities
        self._references = fresh._references
        self._migration = fresh._migration
        self._loaded_data = fresh._loaded_data
        self._speakers = fresh._speakers
        self._t_high = fresh._t_high
        self._t_low = fresh._t_low
        self._embedding_model = fresh._embedding_model
        self._model_matches_flag = fresh._model_matches_flag

        return result

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def available(self) -> bool:
        """Whether this instance was loaded from supported data or a new path."""
        return self._unavailable_reason is None

    @property
    def unavailable_reason(self) -> str | None:
        """Visible reason for the unavailable/read-only state."""
        return self._unavailable_reason

    def require_available(self) -> None:
        """Refuse mutations of an instance loaded from invalid existing data."""
        if not self.available:
            raise LibraryUnavailableError(self._unavailable_reason)

    def match(
        self, embedding: np.ndarray, *, corrected_origins: list[dict] | None = None
    ) -> list[Match]:
        """Match against a freshly recovered snapshot, including old instances."""
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        from .persistence import read_library_data

        with store_guard(self._path.parent):
            target = self._fresh_for_read(read_library_data)
            if not target.available:
                log.warning(
                    "SpeakerLibrary.match unavailable: %s", target.unavailable_reason
                )
                return []
            if target._schema_version == 2:
                # Legacy callers lack the tuple/config qualification contract.
                return []
            return MatchMixin.match(
                target, embedding, corrected_origins=corrected_origins
            )

    def _fresh_for_read(self, read_library_data) -> SpeakerLibrary:
        """Use unsaved state only while its persisted base is still current."""
        try:
            current = read_library_data(self._path)
        except LibraryUnavailableError:
            return SpeakerLibrary._load_unlocked(
                self._path,
                current_model=getattr(self, "_current_model_id", EMBEDDING_MODEL_ID),
            )
        if current == self._loaded_data:
            return self
        return SpeakerLibrary._load_unlocked(
            self._path,
            current_model=getattr(self, "_current_model_id", EMBEDDING_MODEL_ID),
        )

    def _saved_person_member_refs(
        self, source: str, member_id: str
    ) -> list[tuple[str, str]] | None:
        """Return all source members linked to this library member, if any."""
        if self._path is None:
            return [(source, member_id)]
        from scarecrow.speaker_identities import get_identity_store

        if getattr(self, "_identity_admission_catalog_loaded", False):
            catalog = self._identity_admission_catalog
        else:
            catalog = get_identity_store(self._path.parent).catalog()
        owners = [
            person
            for person in catalog["people"]
            if any(
                item["source"] == source and item["member_id"] == member_id
                for item in person["members"]
            )
        ]
        if len(owners) > 1:
            return None
        if not owners:
            return [(source, member_id)]
        return [(item["source"], item["member_id"]) for item in owners[0]["members"]]

    def _count_linked_samples(self, member_refs: list[tuple[str, str]]) -> int:
        """Count samples across linked source stores for one saved person."""
        voice_references = {}
        if any(source == "voice_references" for source, _ in member_refs):
            from scarecrow.voice_reference_lifecycle_model import _voice_data

            voice_references = _voice_data(self._path.parent)["references"]
        return _count_person_samples(member_refs, self._speakers, voice_references)

    def admit(
        self,
        name: str,
        embedding: np.ndarray,
        meta: SampleMeta,
        *,
        explicit_member_id: str | None = None,
    ) -> AdmitResult:
        """Admit only to a clear source member when names identify a merged person."""
        if not self.available:
            log.warning("SpeakerLibrary.admit unavailable: %s", self.unavailable_reason)
            return AdmitResult(False, "library_unavailable", None, None)
        if self._schema_version == 1:
            from .matching import validate_admission

            admission_error = validate_admission(embedding, meta, self._embedding_model)
            if admission_error is not None:
                return AdmitResult(False, admission_error, None, None)
            target_person = None
            member_id = explicit_member_id or name
            if self._path is not None:
                from scarecrow.speaker_identities import get_identity_store
                from scarecrow.speaker_identity_model import normalize_query

                if getattr(self, "_identity_admission_catalog_loaded", False):
                    catalog = self._identity_admission_catalog
                else:
                    store = get_identity_store(self._path.parent)
                    catalog = store.catalog()
                    if getattr(self, "_cache_identity_admission_catalog", False):
                        self._identity_admission_catalog = catalog
                        self._identity_admission_catalog_loaded = True
                matching_people = [
                    person
                    for person in catalog["people"]
                    if normalize_query(name)
                    in {
                        normalize_query(person["preferred_name"]),
                        *(normalize_query(alias) for alias in person["aliases"]),
                    }
                ]
                if len(matching_people) > 1:
                    return AdmitResult(False, "ambiguous_person_name", None, None)
                if matching_people:
                    target_person = matching_people[0]
                    known_members = [
                        item
                        for item in target_person["members"]
                        if item["source"] == "known_speakers"
                        and item["continuity_status"] == "valid"
                    ]
                    if explicit_member_id is not None:
                        selected = [
                            item
                            for item in known_members
                            if item["member_id"] == explicit_member_id
                        ]
                        if len(selected) != 1:
                            return AdmitResult(
                                False, "unknown_person_member", None, None
                            )
                        member_id = selected[0]["member_id"]
                    elif len(known_members) == 1:
                        member_id = known_members[0]["member_id"]
                    elif len(known_members) > 1:
                        return AdmitResult(
                            False, "ambiguous_grouped_member", None, None
                        )
                    else:
                        return AdmitResult(
                            False, "no_eligible_person_member", None, None
                        )
                else:
                    # A saved person's rename can remove a source-member label
                    # from its searchable aliases without unlinking that member.
                    # Resolve the legacy key independently so its admission
                    # still observes the aggregate person capacity.
                    member_owners = [
                        person
                        for person in catalog["people"]
                        if any(
                            item["source"] == "known_speakers"
                            and item["member_id"] == member_id
                            for item in person["members"]
                        )
                    ]
                    if len(member_owners) > 1:
                        return AdmitResult(
                            False, "ambiguous_grouped_member", None, None
                        )
                    if member_owners:
                        target_person = member_owners[0]
                    elif explicit_member_id is not None:
                        return AdmitResult(False, "unknown_person_member", None, None)
            if target_person is not None:
                sample_id = _make_sample_id(member_id, meta.session, embedding)
                existing = self._speakers.get(member_id, [])
                if any(sample["sample_id"] == sample_id for sample in existing):
                    return AdmitResult(False, "duplicate", sample_id, None)
                member_refs = [
                    (item["source"], item["member_id"])
                    for item in target_person["members"]
                ]
                total_samples = self._count_linked_samples(member_refs)
                if total_samples >= MAX_SAMPLES_PER_PERSON:
                    return AdmitResult(False, "capacity_full", None, None)
            # The identity catalog stores the member's original evidence as an
            # anchor. New library samples preserve continuity through overlap
            # with that anchor, while merge undo compares the live source
            # fingerprint. Updating the sidecar here would happen before a
            # surrounding commit publishes the library and could leave false
            # evidence if that save fails.
            return super().admit(member_id, embedding, meta)
        from .matching import validate_admission

        reason = validate_admission(embedding, meta, self._embedding_model)
        if reason is not None:
            return AdmitResult(False, reason, None, None)
        target_person = None
        if self._path is not None:
            from scarecrow.speaker_identities import get_identity_store
            from scarecrow.speaker_identity_model import normalize_query

            if getattr(self, "_identity_admission_catalog_loaded", False):
                catalog = self._identity_admission_catalog
            else:
                catalog = get_identity_store(self._path.parent).catalog()
            normalized_name = normalize_query(name)
            matching_people = [
                person
                for person in catalog["people"]
                if normalized_name
                in {
                    normalize_query(person["person_id"]),
                    normalize_query(person["preferred_name"]),
                    *(normalize_query(alias) for alias in person["aliases"]),
                }
            ]
            if len(matching_people) > 1:
                return AdmitResult(False, "ambiguous_person_name", None, None)
            if matching_people:
                target_person = matching_people[0]
                known_members = [
                    item
                    for item in target_person["members"]
                    if item["source"] == "known_speakers"
                    and item["continuity_status"] == "valid"
                ]
                if explicit_member_id is not None:
                    selected = [
                        item
                        for item in known_members
                        if item["member_id"] == explicit_member_id
                    ]
                    if len(selected) != 1:
                        return AdmitResult(False, "unknown_person_member", None, None)
                    key = selected[0]["member_id"]
                elif len(known_members) == 1:
                    key = known_members[0]["member_id"]
                elif len(known_members) > 1:
                    return AdmitResult(False, "ambiguous_grouped_member", None, None)
                else:
                    return AdmitResult(False, "no_eligible_person_member", None, None)
            elif explicit_member_id is not None:
                try:
                    key = self.resolve_identity(explicit_member_id)
                except KeyError:
                    return AdmitResult(False, "unknown_person_member", None, None)
            else:
                try:
                    key = self.resolve_identity(name)
                except KeyError:
                    key = self.create_identity(name)
        else:
            try:
                key = self.resolve_identity(explicit_member_id or name)
            except KeyError:
                key = self.create_identity(explicit_member_id or name)
        for sample in self._speakers[key]:
            if (
                sample["meta"]["session"] == meta.session
                and sample["embedding"] == embedding.tolist()
            ):
                return AdmitResult(False, "duplicate", sample["sample_id"], None)
        member_refs = (
            [(item["source"], item["member_id"]) for item in target_person["members"]]
            if target_person is not None
            else self._saved_person_member_refs("known_speakers", key)
        )
        if member_refs is None:
            return AdmitResult(False, "ambiguous_grouped_member", None, None)
        if self._count_linked_samples(member_refs) >= MAX_SAMPLES_PER_PERSON:
            return AdmitResult(False, "capacity_full", None, None)
        result = super().admit(key, embedding, meta)
        if result.ok:
            sample = next(
                s for s in self._speakers[key] if s["sample_id"] == result.sample_id
            )
            ref = legacy_reference(key, sample)
            self._references[ref["reference_id"]] = ref
            self._drop_orphan_references()
        return result

    def stats(self) -> dict:
        """Return counters from the latest recovered library snapshot."""
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        from .persistence import read_library_data

        with store_guard(self._path.parent):
            return self._fresh_for_read(read_library_data)._stats_unlocked()

    def _stats_unlocked(self) -> dict:
        """Summarize this already-fresh snapshot without reacquiring the gate."""
        samples_per_speaker = {
            name: len(samples) for name, samples in self._speakers.items()
        }
        result = {
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "total_speakers": len(self._speakers),
            "total_samples": sum(samples_per_speaker.values()),
            "samples_per_speaker": samples_per_speaker,
            "embedding_model": self._embedding_model,
            "thresholds": {"T_high": self._t_high, "T_low": self._t_low},
        }
        if self._schema_version == 2:
            result["schema_version"] = 2
            result["identities"] = copy.deepcopy(self._identities)
        return result

    @property
    def embedding_model(self) -> str:
        """Embedding model ID recorded in this library."""
        return self._embedding_model

    @property
    def thresholds(self) -> tuple[float, float]:
        """Current ``(T_high, T_low)`` thresholds."""
        return (self._t_high, self._t_low)

    def model_matches(self) -> bool:
        """Return ``True`` if the stored model matches the current model.

        Returns:
            ``True`` when this library was loaded with a matching model ID.
        """
        return self._model_matches_flag

    # ------------------------------------------------------------------
    # Calibration
    # ------------------------------------------------------------------

    def set_thresholds(self, t_high: float, t_low: float) -> None:
        """Update confidence thresholds (e.g. after calibration).

        Does NOT call :meth:`save` -- caller must persist explicitly.

        Args:
            t_high: New high-confidence threshold (0-1).
            t_low: New low-confidence threshold (0-1).

        Raises:
            ValueError: If either threshold is not finite (NaN/Infinity) --
                INV-8: the library never persists non-finite numeric values.
        """
        self.require_available()
        if not (math.isfinite(t_high) and math.isfinite(t_low)):
            raise ValueError(
                "SpeakerLibrary.set_thresholds: non-finite threshold(s) "
                f"T_high={t_high!r} T_low={t_low!r} rejected (INV-8)"
            )
        self._t_high = t_high
        self._t_low = t_low
        log.debug(
            "SpeakerLibrary: thresholds updated T_high=%.3f T_low=%.3f", t_high, t_low
        )

    # ------------------------------------------------------------------
    # Eviction / pruning
    # ------------------------------------------------------------------

    def evict(self, name: str, sample_id: str) -> bool:
        """Remove a specific sample by ID.

        Args:
            name: Speaker name.
            sample_id: Hex sample ID to remove.

        Returns:
            ``True`` if the sample was found and removed, ``False`` otherwise.
        """
        self.require_available()
        if self._schema_version == 2:
            try:
                name = self.resolve_identity(name)
            except KeyError:
                return False
        samples = self._speakers.get(name)
        if not samples:
            return False
        before = len(samples)
        self._speakers[name] = [s for s in samples if s["sample_id"] != sample_id]
        if not self._speakers[name] and self._schema_version == 1:
            del self._speakers[name]
        if self._schema_version == 2:
            self._drop_orphan_references()
        return len(self._speakers.get(name, [])) < before

    def prune(self, name: str) -> int:
        """Remove all samples for *name*.

        Args:
            name: Speaker name to remove entirely.

        Returns:
            Number of samples that were removed.
        """
        self.require_available()
        if self._schema_version == 2:
            try:
                name = self.resolve_identity(name)
            except KeyError:
                return 0
            samples = self._speakers[name]
            self._speakers[name] = []
            self._drop_orphan_references()
        else:
            samples = self._speakers.pop(name, [])
        count = len(samples)
        log.debug("SpeakerLibrary.prune: removed %d sample(s) for %r", count, name)
        return count
