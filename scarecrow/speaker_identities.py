"""Durable local identity metadata store, reversible grouping, and store operations."""

from __future__ import annotations

import copy
import fcntl
import functools
import hashlib
import json
import threading
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes

from .speaker_identity_model import (
    FEATURE_CAPABILITY,
    MAX_ALIASES_PER_PERSON,
    MAX_MEMBERS_PER_PERSON,
    MAX_METADATA_BYTES,
    MAX_PEOPLE,
    SCHEMA_VERSION,
    SPEAKER_IDENTITIES_FILENAME,
    AmbiguousPersonError,
    ContinuityStatus,
    IncompatibleMetadataError,
    MemberKeyEnrolledError,
    MemberRef,
    PeopleError,
    Person,
    SourceEvidenceUnavailableError,
    SourceMemberMissingError,
    StalePreviewError,
    StaleRevisionError,
    UndoInvalidatedError,
    UndoUnavailableError,
    fingerprint_member,
    fingerprint_members,
    member_continuity_from_evidence,
    normalize_query,
    validate_bounded_text,
)


def _locked(method):
    """Synchronize with thread lock and exclusive flock, reloading on entry."""

    @functools.wraps(method)
    def wrapper(self: SpeakerIdentityStore, *args, **kwargs):
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.recordings_root, create=True), self._thread_lock:
            if self._depth > 0:
                return method(self, *args, **kwargs)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = self.path.with_name(self.path.name + ".lock")
            with open(lock_path, "a") as lock_file:
                fcntl.flock(lock_file, fcntl.LOCK_EX)
                self._depth += 1
                try:
                    self._load()
                    return method(self, *args, **kwargs)
                finally:
                    self._depth -= 1
                    fcntl.flock(lock_file, fcntl.LOCK_UN)

    return wrapper


def _read_locked(method):
    """Read one atomic file snapshot without creating files or directories."""

    @functools.wraps(method)
    def wrapper(self: SpeakerIdentityStore, *args, **kwargs):
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.recordings_root), self._thread_lock:
            if self._depth == 0:
                self._load()
            return method(self, *args, **kwargs)

    return wrapper


@contextmanager
def _exclusive_lock(path: Path):
    """Lock a source store's canonical sibling lock file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _source_transaction_locked(method):
    """Lock source libraries before the identity sidecar, matching writer order."""
    identity_locked = _locked(method)

    @functools.wraps(method)
    def wrapper(self: SpeakerIdentityStore, *args, **kwargs):
        from scarecrow.speaker_library.primitives import _library_lock
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        root = self.recordings_root
        with store_guard(root, create=True), ExitStack() as locks:
            locks.enter_context(_library_lock(root / "known_speakers.json"))
            locks.enter_context(_exclusive_lock(root / "voice_references.json.lock"))
            return identity_locked(self, *args, **kwargs)

    return wrapper


class SpeakerIdentityStore:
    """Durable JSON-backed identity metadata store with atomic flock operations."""

    def __init__(self, recordings_root: Path | str) -> None:
        self.recordings_root = Path(recordings_root).resolve()
        self.path = self.recordings_root / SPEAKER_IDENTITIES_FILENAME
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._revision = 0
        self._people: dict[str, Person] = {}
        self._undo: dict | None = None
        from scarecrow.voice_reference_lifecycle_storage import store_guard

        with store_guard(self.recordings_root):
            self._load()

    def _load(self) -> None:
        self._people = {}
        self._undo = None
        self._revision = 0
        if not self.path.exists():
            return
        try:
            with self.path.open("rb") as stream:
                raw_bytes = stream.read(MAX_METADATA_BYTES + 1)
            if len(raw_bytes) > MAX_METADATA_BYTES:
                raise IncompatibleMetadataError("metadata file exceeds size limit")
            data = json.loads(raw_bytes.decode("utf-8"))
            if not isinstance(data, dict) or set(data) != {
                "version",
                "feature_capability",
                "revision",
                "people",
                "undo",
            }:
                raise IncompatibleMetadataError("root must be a JSON object")
            version = data.get("version")
            if type(version) is not int or version != SCHEMA_VERSION:
                raise IncompatibleMetadataError("unsupported schema version")
            capability = data.get("feature_capability")
            if capability != FEATURE_CAPABILITY:
                raise IncompatibleMetadataError("unsupported feature capability")
            revision = data.get("revision")
            if type(revision) is not int or revision < 0:
                raise IncompatibleMetadataError("identity metadata revision is invalid")
            self._revision = revision
            people_raw = data.get("people", {})
            if not isinstance(people_raw, dict) or len(people_raw) > MAX_PEOPLE:
                raise IncompatibleMetadataError("identity metadata has invalid people")
            for pid, pdata in people_raw.items():
                if not isinstance(pid, str) or not isinstance(pdata, dict):
                    raise IncompatibleMetadataError(
                        "identity metadata has invalid person"
                    )
                person = Person.from_dict(pdata)
                if person.person_id != pid:
                    raise IncompatibleMetadataError(
                        "identity metadata person key mismatch"
                    )
                self._people[pid] = person
            enrolled: set[str] = set()
            for person in self._people.values():
                for member in person.members:
                    if member.key in enrolled:
                        raise IncompatibleMetadataError(
                            "identity metadata repeats a source member"
                        )
                    enrolled.add(member.key)
            undo = data.get("undo")
            if undo is not None and not isinstance(undo, dict):
                raise IncompatibleMetadataError("identity undo data is invalid")
            if undo is not None:
                allowed_undo_keys = {
                    "merged_person_id",
                    "original_person_1",
                    "original_person_2",
                    "evidence_fingerprints",
                    "merged_at_revision",
                    "merged_person_snapshot",
                    "invalidated",
                }
                if set(undo) - allowed_undo_keys:
                    raise IncompatibleMetadataError("identity undo data is invalid")
                first = Person.from_dict(undo["original_person_1"])
                second = Person.from_dict(undo["original_person_2"])
                merged_snapshot = Person.from_dict(undo["merged_person_snapshot"])
                merged_revision = undo["merged_at_revision"]
                if (
                    first.person_id == second.person_id
                    or undo["merged_person_id"] != first.person_id
                    or merged_snapshot.person_id != first.person_id
                    or type(merged_revision) is not int
                    or not 0 < merged_revision <= self._revision
                    or not isinstance(undo["evidence_fingerprints"], dict)
                    or (
                        "invalidated" in undo
                        and not isinstance(undo["invalidated"], str)
                    )
                ):
                    raise IncompatibleMetadataError("identity undo data is invalid")
            self._undo = undo
        except (
            OSError,
            json.JSONDecodeError,
            UnicodeDecodeError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            if isinstance(exc, IncompatibleMetadataError):
                raise
            raise IncompatibleMetadataError("identity metadata is unreadable") from exc

    def _save(self) -> None:
        self._revision += 1
        data = {
            "version": SCHEMA_VERSION,
            "feature_capability": FEATURE_CAPABILITY,
            "revision": self._revision,
            "people": {pid: p.to_dict() for pid, p in self._people.items()},
            "undo": copy.deepcopy(self._undo),
        }
        encoded = json.dumps(data, indent=2, sort_keys=True).encode("utf-8")
        if len(encoded) > MAX_METADATA_BYTES:
            raise PeopleError("metadata exceeds maximum size limit")
        self.recordings_root.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(self.path, encoded, mode=0o600)

    @property
    @_read_locked
    def revision(self) -> int:
        return self._revision

    @_read_locked
    def is_empty(self) -> bool:
        return len(self._people) == 0

    @_read_locked
    def get_person(self, person_id: str) -> Person | None:
        return self._people.get(person_id)

    @_read_locked
    def find_person_by_member(self, source: str, member_id: str) -> Person | None:
        key = f"{source}:{member_id}"
        for person in self._people.values():
            for m in person.members:
                if m.key == key:
                    return person
        return None

    @_read_locked
    def find_person_by_name(self, name: str) -> Person | None:
        target = normalize_query(name)
        matches = []
        for person in self._people.values():
            if normalize_query(person.preferred_name) == target:
                matches.append(person)
                continue
            if any(normalize_query(a) == target for a in person.aliases):
                matches.append(person)
        if len(matches) > 1:
            raise AmbiguousPersonError("name matches multiple people")
        return matches[0] if matches else None

    @_source_transaction_locked
    def create_person(
        self,
        preferred_name: str,
        members: list[dict] | None = None,
        aliases: list[str] | None = None,
        suggestions_enabled: bool = True,
    ) -> str:
        """Create a new person with explicit members and evidence fingerprints."""
        if len(self._people) >= MAX_PEOPLE:
            raise PeopleError("maximum people capacity reached")
        name = validate_bounded_text(preferred_name, "preferred_name")
        if members is not None and (
            not isinstance(members, list) or len(members) > MAX_MEMBERS_PER_PERSON
        ):
            raise PeopleError("members must be a bounded list")
        person_id = str(uuid.uuid4())
        member_refs = []
        seen_members: set[str] = set()
        for m in members or []:
            if not isinstance(m, dict) or set(m) - {"source", "member_id"}:
                raise PeopleError("member row has an invalid shape")
            source = m.get("source", "known_speakers")
            mid = validate_bounded_text(m.get("member_id", ""), "member_id")
            ref = MemberRef(source, mid)
            if ref.key in seen_members:
                raise PeopleError("person cannot contain duplicate source members")
            seen_members.add(ref.key)
            existing = self.find_person_by_member(source, mid)
            if existing is not None:
                raise MemberKeyEnrolledError("source member is already enrolled")
            fp = fingerprint_member(self.recordings_root, source, mid)
            member_refs.append(MemberRef(source, mid, fp, self._revision + 1))
        person = Person(
            person_id=person_id,
            preferred_name=name,
            aliases=aliases,
            suggestions_enabled=suggestions_enabled,
            members=member_refs,
            created_at_revision=self._revision + 1,
            updated_at_revision=self._revision + 1,
        )
        self._people[person_id] = person
        self._save()
        return person_id

    @_source_transaction_locked
    def ensure_members(self, rows: list[dict]) -> list[str]:
        """Create distinct people for source identities not yet catalogued.

        Source existence and fingerprints are checked for every new row before
        any metadata is published, so a partial inventory cannot leave a
        partly initialized People catalog.
        """
        if not isinstance(rows, list) or len(rows) > MAX_PEOPLE:
            raise PeopleError("member inventory must be a list")
        pending: list[tuple[str, str, str, dict]] = []
        seen: set[str] = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {
                "source",
                "member_id",
                "preferred_name",
                "expected_evidence",
            }:
                raise PeopleError("member inventory row has an invalid shape")
            source = row["source"]
            member_id = validate_bounded_text(row["member_id"], "member_id")
            preferred_name = validate_bounded_text(
                row["preferred_name"], "preferred_name"
            )
            member = MemberRef(source, member_id)
            if member.key in seen:
                raise PeopleError("member inventory contains a duplicate source member")
            seen.add(member.key)
            if self.find_person_by_member(source, member_id) is not None:
                continue
            expected = row["expected_evidence"]
            if not isinstance(expected, dict):
                raise PeopleError("source evidence is missing from member inventory")
            pending.append((source, member_id, preferred_name, expected))
        if len(self._people) + len(pending) > MAX_PEOPLE:
            raise PeopleError("maximum people capacity reached")
        actual = fingerprint_members(
            self.recordings_root,
            [(source, member_id) for source, member_id, _, _ in pending],
        )
        for source, member_id, _, expected in pending:
            evidence = actual[f"{source}:{member_id}"]
            if evidence is None:
                raise SourceMemberMissingError(
                    "source identity disappeared during setup"
                )
            if expected != evidence:
                raise StaleRevisionError("source library changed during People setup")
        created: list[str] = []
        for source, member_id, preferred_name, _ in pending:
            evidence = actual[f"{source}:{member_id}"]
            person_id = str(uuid.uuid4())
            member = MemberRef(source, member_id, evidence, self._revision + 1)
            person = Person(
                person_id=person_id,
                preferred_name=preferred_name,
                members=[member],
                created_at_revision=self._revision + 1,
                updated_at_revision=self._revision + 1,
            )
            self._people[person_id] = person
            created.append(person_id)
        if created:
            self._save()
        return created

    @_read_locked
    def catalog(self) -> dict:
        """Return one revision-consistent, vector-free people snapshot."""
        people_snapshot = list(self._people.values())
        members = [member for person in people_snapshot for member in person.members]
        evidence_unavailable = False
        try:
            source_evidence = fingerprint_members(
                self.recordings_root,
                [(member.source, member.member_id) for member in members],
            )
        except SourceEvidenceUnavailableError:
            source_evidence = {}
            evidence_unavailable = True
        people = self._summaries(
            people_snapshot,
            source_evidence=source_evidence,
            evidence_unavailable=evidence_unavailable,
        )
        undo_available = self._undo_is_eligible(source_evidence)
        return {
            "revision": self._revision,
            "people": people,
            "undo": {
                "available": undo_available,
                "person_id": self._undo.get("merged_person_id")
                if undo_available
                else None,
                "undo_revision": self._undo.get("merged_at_revision")
                if undo_available
                else None,
            },
        }

    def _summaries(
        self,
        people: list[Person],
        source_evidence: dict[str, dict | None] | None = None,
        evidence_unavailable: bool = False,
    ) -> list[dict]:
        """Build summaries from one bounded read of each source library."""
        members = [member for person in people for member in person.members]
        if evidence_unavailable:
            statuses = {
                member.key: ContinuityStatus.EVIDENCE_CONFLICT for member in members
            }
        else:
            try:
                evidence = source_evidence
                if evidence is None:
                    evidence = fingerprint_members(
                        self.recordings_root,
                        [(member.source, member.member_id) for member in members],
                    )
                statuses = {
                    member.key: member_continuity_from_evidence(
                        member, evidence.get(member.key)
                    )
                    for member in members
                }
            except SourceEvidenceUnavailableError:
                statuses = {
                    member.key: ContinuityStatus.EVIDENCE_CONFLICT for member in members
                }
        return [person.to_summary(statuses) for person in people]

    def _undo_is_eligible(
        self, source_evidence: dict[str, dict | None] | None = None
    ) -> bool:
        """Check persisted undo state against one current source snapshot."""
        undo = self._undo
        if undo is None or undo.get("invalidated"):
            return False
        person_id = undo.get("merged_person_id")
        person = self._people.get(person_id)
        if person is None or person.to_dict() != undo.get("merged_person_snapshot"):
            return False
        if source_evidence is None:
            try:
                source_evidence = fingerprint_members(
                    self.recordings_root,
                    [(member.source, member.member_id) for member in person.members],
                )
            except SourceEvidenceUnavailableError:
                return False
        saved_evidence = undo.get("evidence_fingerprints", {})
        member_keys = {member.key for member in person.members}
        return set(saved_evidence) == member_keys and all(
            source_evidence.get(key) == saved_evidence[key] for key in member_keys
        )

    @_locked
    def edit_person(
        self,
        person_id: str,
        preferred_name: str | None = None,
        aliases: list[str] | None = None,
        suggestions_enabled: bool | None = None,
        expected_revision: int | None = None,
    ) -> Person:
        """Update preferred name, aliases, or suggestions toggle."""
        if expected_revision is not None and expected_revision != self._revision:
            raise StaleRevisionError(
                f"expected revision {expected_revision} but current is {self._revision}"
            )
        person = self._people.get(person_id)
        if person is None:
            raise PeopleError("person not found")

        # Preserve an undo record when any merged identity data changes.
        if self._undo and self._undo.get("merged_person_id") == person_id:
            if (
                suggestions_enabled is not None
                and suggestions_enabled != person.suggestions_enabled
            ):
                self._undo["invalidated"] = (
                    "suggestions setting changed since merge; undo invalidated"
                )
            elif preferred_name is not None and preferred_name != person.preferred_name:
                self._undo["invalidated"] = (
                    "preferred name changed since merge; undo invalidated"
                )
            elif (
                aliases is not None
                and Person._clean_aliases(aliases, person.preferred_name)
                != person.aliases
            ):
                self._undo["invalidated"] = (
                    "aliases changed since merge; undo invalidated"
                )

        if preferred_name is not None:
            new_name = validate_bounded_text(preferred_name, "preferred_name")
            old_name = person.preferred_name
            if old_name != new_name:
                person.preferred_name = new_name
                editable_aliases = aliases if aliases is not None else person.aliases
                # Keep the old preferred name searchable across a rename.
                person.aliases = Person._clean_aliases(
                    [*editable_aliases, old_name], new_name
                )
            elif aliases is not None:
                person.aliases = Person._clean_aliases(aliases, person.preferred_name)
        elif aliases is not None:
            person.aliases = Person._clean_aliases(aliases, person.preferred_name)
        if suggestions_enabled is not None:
            if type(suggestions_enabled) is not bool:
                raise PeopleError("suggestions_enabled must be a boolean")
            person.suggestions_enabled = suggestions_enabled
        person.updated_at_revision = self._revision + 1
        self._save()
        return person

    @_source_transaction_locked
    def merge_preview(self, person_id_1: str, person_id_2: str) -> dict:
        """Return a vector-free, source-evidence-free merge preview."""
        preview = self._merge_preview(person_id_1, person_id_2)
        preview.pop("evidence_fingerprints", None)
        return preview

    def _merge_preview(self, person_id_1: str, person_id_2: str) -> dict:
        """Build a merge preview while the caller holds the store lock."""
        """Preview explicit merge of two people, generating a revision-bound digest."""
        if person_id_1 == person_id_2:
            raise PeopleError("cannot merge a person with themselves")
        p1 = self._people.get(person_id_1)
        p2 = self._people.get(person_id_2)
        if p1 is None or p2 is None:
            raise PeopleError("one or both people not found")

        merged_name = p1.preferred_name
        merged_aliases = Person._clean_aliases(
            p1.aliases + p2.aliases + [p2.preferred_name], merged_name
        )
        alias_count = len(
            {
                normalize_query(alias)
                for alias in p1.aliases + p2.aliases + [p2.preferred_name]
                if normalize_query(alias) != normalize_query(merged_name)
            }
        )
        if alias_count > MAX_ALIASES_PER_PERSON:
            raise PeopleError("too many aliases to merge these people")
        merged_suggestions = p1.suggestions_enabled and p2.suggestions_enabled
        combined_members = [m.to_dict() for m in p1.members] + [
            m.to_dict() for m in p2.members
        ]
        if len(combined_members) > MAX_MEMBERS_PER_PERSON:
            raise PeopleError("too many members to merge these people")

        evidence_fingerprints = {}
        canonical_sample_count = 0
        voice_references = None
        from scarecrow.speaker_library.primitives import MAX_SAMPLES_PER_PERSON

        for m in p1.members + p2.members:
            evidence = fingerprint_member(self.recordings_root, m.source, m.member_id)
            evidence_fingerprints[m.key] = evidence
            if m.source == "known_speakers":
                canonical_sample_count += evidence["sample_count"]
            else:
                if voice_references is None:
                    from scarecrow.voice_reference_lifecycle_model import _voice_data

                    voice_references = _voice_data(self.recordings_root)["references"]
                canonical_sample_count += int(
                    isinstance(voice_references.get(m.member_id), dict)
                )

        if canonical_sample_count > MAX_SAMPLES_PER_PERSON:
            raise PeopleError(
                f"these people have {canonical_sample_count} existing voice samples "
                f"combined; a person can have at most {MAX_SAMPLES_PER_PERSON}"
            )

        digest_payload = {
            "revision": self._revision,
            "person_1": p1.to_dict(),
            "person_2": p2.to_dict(),
            "evidence": evidence_fingerprints,
        }
        digest = hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True).encode()
        ).hexdigest()

        return {
            "schema": "people_merge_preview_v1",
            "preview_digest": digest,
            "merged": {
                "person_id": p1.person_id,
                "preferred_name": merged_name,
                "aliases": merged_aliases,
                "suggestions_enabled": merged_suggestions,
                "members": [
                    {"source": item["source"], "member_id": item["member_id"]}
                    for item in combined_members
                ],
            },
            "person_1": p1.to_summary(),
            "person_2": p2.to_summary(),
            "evidence_fingerprints": evidence_fingerprints,
        }

    @_source_transaction_locked
    def merge_confirm(
        self, person_id_1: str, person_id_2: str, preview_digest: str, confirmed: bool
    ) -> dict:
        """Execute atomic merge under lock with preview-guard verification."""
        if confirmed is not True:
            raise PeopleError("merge requires explicit confirmation")
        preview = self._merge_preview(person_id_1, person_id_2)
        if preview["preview_digest"] != preview_digest:
            raise StalePreviewError("merge preview is stale; please preview again")

        p1 = self._people[person_id_1]
        p2 = self._people[person_id_2]
        merged_meta = preview["merged"]
        combined_members = [member.to_dict() for member in [*p1.members, *p2.members]]

        self._undo = {
            "merged_person_id": person_id_1,
            "original_person_1": p1.to_dict(),
            "original_person_2": p2.to_dict(),
            "evidence_fingerprints": preview["evidence_fingerprints"],
            "merged_at_revision": self._revision + 1,
            "merged_person_snapshot": None,
        }

        p1.preferred_name = merged_meta["preferred_name"]
        p1.aliases = merged_meta["aliases"]
        p1.suggestions_enabled = merged_meta["suggestions_enabled"]
        p1.members = [MemberRef.from_dict(member) for member in combined_members]
        p1.updated_at_revision = self._revision + 1
        del self._people[person_id_2]
        self._undo["merged_person_snapshot"] = p1.to_dict()

        self._save()
        return p1.to_summary()

    @_source_transaction_locked
    def undo_merge(self, person_id: str, undo_revision: int, confirmed: bool) -> dict:
        """Restore original identities after relaunch if evidence is unchanged."""
        if confirmed is not True:
            raise PeopleError("undo requires explicit confirmation")
        if type(undo_revision) is not int:
            raise PeopleError("undo revision must be an integer")
        if not self._undo or self._undo.get("merged_person_id") != person_id:
            raise UndoUnavailableError("no undo record is available")

        merged_revision = self._undo.get("merged_at_revision")
        if undo_revision != merged_revision:
            raise StaleRevisionError("undo token does not match the merge")
        if not self._undo_is_eligible():
            raise UndoInvalidatedError(
                self._undo.get("invalidated") or "identity data changed since merge"
            )

        orig_1 = Person.from_dict(self._undo["original_person_1"])
        orig_2 = Person.from_dict(self._undo["original_person_2"])

        self._people[orig_1.person_id] = orig_1
        self._people[orig_2.person_id] = orig_2
        self._undo = None
        self._save()

        return {
            "restored_person_1": orig_1.to_summary(),
            "restored_person_2": orig_2.to_summary(),
        }

    @_read_locked
    def search_people(self, query: str) -> list[dict]:
        """Unicode-normalized search across preferred name, aliases, and members."""
        q = normalize_query(query)
        if not q:
            return []
        matches: list[Person] = []
        for person in self._people.values():
            if q in normalize_query(person.preferred_name):
                matches.append(person)
                continue
            if any(q in normalize_query(a) for a in person.aliases):
                matches.append(person)
                continue
            if any(q in normalize_query(m.member_id) for m in person.members):
                matches.append(person)
        return self._summaries(matches)

    @_read_locked
    def list_people(self) -> list[dict]:
        """Vector-free list of all people with continuity status."""
        return self._summaries(list(self._people.values()))


def get_identity_store(
    recordings_root: Path | str | None,
) -> SpeakerIdentityStore | None:
    """Load a fresh instance so other processes' writes become visible."""
    if recordings_root is None:
        return None
    return SpeakerIdentityStore(Path(recordings_root).resolve())
