"""Data model, exceptions, and continuity checking for speaker identities."""

from __future__ import annotations

import copy
import hashlib
import json
import unicodedata
from enum import StrEnum
from pathlib import Path

SPEAKER_IDENTITIES_FILENAME = "speaker_identities.json"
FEATURE_CAPABILITY = "grouped_people_v1"
SCHEMA_VERSION = 1
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_PEOPLE = 1000
MAX_MEMBERS_PER_PERSON = 100
MAX_ALIASES_PER_PERSON = 32
MAX_TEXT_LENGTH = 128
MAX_SOURCE_LIBRARY_BYTES = 16 * 1024 * 1024


class PeopleError(ValueError):
    """Base error for identity metadata operations."""


class StaleRevisionError(PeopleError):
    """Metadata was modified concurrently; reload before editing."""


class StalePreviewError(PeopleError):
    """Merge preview is stale due to intervening changes."""


class UndoUnavailableError(PeopleError):
    """No undo record is available for the requested person."""


class UndoInvalidatedError(PeopleError):
    """Intervening edits or evidence changes invalidated the undo record."""


class AmbiguousPersonError(PeopleError):
    """A search or query matched multiple distinct people ambiguously."""


class IncompatibleMetadataError(PeopleError):
    """Metadata schema version or feature capability is unsupported."""


class MemberKeyEnrolledError(PeopleError):
    """Source member is already enrolled in another person."""


class SourceMemberMissingError(PeopleError):
    """The referenced identity is absent from its source store."""


class SourceEvidenceUnavailableError(PeopleError):
    """The source store is unreadable or outside its supported bounds."""


class ContinuityStatus(StrEnum):
    """Evidence continuity status for a member."""

    VALID = "valid"
    DISAPPEARED = "disappeared"
    EVIDENCE_CONFLICT = "evidence_conflict"


def normalize_query(text: str) -> str:
    """Unicode NFKC casefolded text for comparison and search."""
    return unicodedata.normalize("NFKC", str(text)).strip().casefold()


def validate_bounded_text(
    value: object, field_name: str, max_len: int = MAX_TEXT_LENGTH
) -> str:
    """Validate a non-empty, bounded string."""
    if not isinstance(value, str):
        raise PeopleError(f"{field_name} must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise PeopleError(f"{field_name} must not be empty")
    if len(cleaned.encode("utf-8")) > max_len:
        raise PeopleError(f"{field_name} exceeds max length {max_len}")
    return cleaned


class MemberRef:
    """Namespace-qualified member identity pointing to an underlying store."""

    def __init__(
        self,
        source: str,
        member_id: str,
        source_evidence: dict | None = None,
        added_at_revision: int = 0,
    ) -> None:
        if source not in ("known_speakers", "voice_references"):
            raise PeopleError(f"unsupported source namespace: {source}")
        self.source = source
        self.member_id = validate_bounded_text(member_id, "member_id")
        if source_evidence is None:
            source_evidence = {}
        if not isinstance(source_evidence, dict):
            raise PeopleError("member evidence must be an object")
        if type(added_at_revision) is not int or added_at_revision < 0:
            raise PeopleError("member revision is invalid")
        self.source_evidence = copy.deepcopy(source_evidence)
        self.added_at_revision = added_at_revision

    @property
    def key(self) -> str:
        return f"{self.source}:{self.member_id}"

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "member_id": self.member_id,
            "source_evidence": copy.deepcopy(self.source_evidence),
            "added_at_revision": self.added_at_revision,
        }

    @classmethod
    def from_dict(cls, data: dict) -> MemberRef:
        if not isinstance(data, dict) or set(data) != {
            "source",
            "member_id",
            "source_evidence",
            "added_at_revision",
        }:
            raise PeopleError("member metadata has an invalid structure")
        return cls(
            source=data["source"],
            member_id=data["member_id"],
            source_evidence=data.get("source_evidence", {}),
            added_at_revision=data.get("added_at_revision", 0),
        )


class Person:
    """A durable identity grouping one or more source members."""

    def __init__(
        self,
        person_id: str,
        preferred_name: str,
        aliases: list[str] | None = None,
        suggestions_enabled: bool = True,
        members: list[MemberRef] | None = None,
        created_at_revision: int = 0,
        updated_at_revision: int = 0,
    ) -> None:
        self.person_id = validate_bounded_text(person_id, "person_id")
        self.preferred_name = validate_bounded_text(preferred_name, "preferred_name")
        self.aliases = self._clean_aliases(aliases or [], self.preferred_name)
        if type(suggestions_enabled) is not bool:
            raise PeopleError("suggestions_enabled must be a boolean")
        members = members or []
        if (
            not isinstance(members, (list, tuple))
            or len(members) > MAX_MEMBERS_PER_PERSON
        ):
            raise PeopleError("members must be a bounded list")
        if type(created_at_revision) is not int or created_at_revision < 0:
            raise PeopleError("person creation revision is invalid")
        if type(updated_at_revision) is not int or updated_at_revision < 0:
            raise PeopleError("person update revision is invalid")
        self.suggestions_enabled = suggestions_enabled
        self.members = list(members or [])
        self.created_at_revision = created_at_revision
        self.updated_at_revision = updated_at_revision

    @staticmethod
    def _clean_aliases(aliases: list[str], preferred_name: str) -> list[str]:
        if not isinstance(aliases, list):
            raise PeopleError("aliases must be a list")
        if len(aliases) > MAX_ALIASES_PER_PERSON:
            raise PeopleError("maximum alias count exceeded")
        seen = set()
        cleaned = []
        pref_key = normalize_query(preferred_name)
        for a in aliases:
            if not isinstance(a, str):
                raise PeopleError("aliases must contain only strings")
            text = unicodedata.normalize("NFC", a.strip())
            if not text:
                raise PeopleError("aliases must not be empty")
            if len(text.encode("utf-8")) > MAX_TEXT_LENGTH:
                raise PeopleError("alias exceeds maximum length")
            k = normalize_query(text)
            if k == pref_key or k in seen:
                continue
            seen.add(k)
            cleaned.append(text)
        return cleaned

    def to_dict(self) -> dict:
        return {
            "person_id": self.person_id,
            "preferred_name": self.preferred_name,
            "aliases": list(self.aliases),
            "suggestions_enabled": self.suggestions_enabled,
            "members": [m.to_dict() for m in self.members],
            "created_at_revision": self.created_at_revision,
            "updated_at_revision": self.updated_at_revision,
        }

    @classmethod
    def from_dict(cls, data: dict) -> Person:
        if not isinstance(data, dict) or set(data) != {
            "person_id",
            "preferred_name",
            "aliases",
            "suggestions_enabled",
            "members",
            "created_at_revision",
            "updated_at_revision",
        }:
            raise PeopleError("person metadata has an invalid structure")
        if not isinstance(data["aliases"], list) or not isinstance(
            data["members"], list
        ):
            raise PeopleError("person metadata contains invalid collections")
        return cls(
            person_id=data["person_id"],
            preferred_name=data["preferred_name"],
            aliases=data.get("aliases", []),
            suggestions_enabled=data.get("suggestions_enabled", True),
            members=[MemberRef.from_dict(m) for m in data["members"]],
            created_at_revision=data.get("created_at_revision", 0),
            updated_at_revision=data.get("updated_at_revision", 0),
        )

    def to_summary(self, continuity: dict[str, ContinuityStatus] | None = None) -> dict:
        """Vector-free summary for Settings, search, and bridge responses."""
        return {
            "person_id": self.person_id,
            "preferred_name": self.preferred_name,
            "aliases": list(self.aliases),
            "suggestions_enabled": self.suggestions_enabled,
            "members": [
                {
                    "source": m.source,
                    "member_id": m.member_id,
                    "sample_count": len(m.source_evidence.get("sample_ids", []))
                    if m.source == "known_speakers"
                    else (
                        1
                        if m.source_evidence.get("state") in ("active", "pending")
                        else 0
                    ),
                    "reference_state": (
                        m.source_evidence.get("state", "unknown")
                        if m.source == "voice_references"
                        else "legacy_samples"
                    ),
                    "continuity_status": (
                        continuity.get(m.key, ContinuityStatus.VALID).value
                        if continuity is not None
                        else ContinuityStatus.VALID.value
                    ),
                }
                for m in self.members
            ],
            "updated_at_revision": self.updated_at_revision,
        }


def fingerprint_member(recordings_root: Path, source: str, member_id: str) -> dict:
    """Capture a bounded source evidence fingerprint for one member."""
    key = f"{source}:{member_id}"
    fingerprint = fingerprint_members(recordings_root, [(source, member_id)])[key]
    if fingerprint is None:
        raise SourceMemberMissingError("source identity is missing")
    return fingerprint


def fingerprint_members(
    recordings_root: Path, members: list[tuple[str, str]]
) -> dict[str, dict | None]:
    """Fingerprint many source members while reading each store only once."""
    root = Path(recordings_root).resolve()
    groups: dict[str, set[str]] = {"known_speakers": set(), "voice_references": set()}
    for source, member_id in members:
        if source not in groups:
            raise PeopleError("unsupported source namespace")
        groups[source].add(validate_bounded_text(member_id, "member_id"))

    fingerprints: dict[str, dict] = {}
    for source, requested_ids in groups.items():
        if not requested_ids:
            continue
        filename = (
            "known_speakers.json"
            if source == "known_speakers"
            else "voice_references.json"
        )
        path = root / filename
        if not path.resolve().is_relative_to(root):
            raise SourceEvidenceUnavailableError(
                "source library path is outside recordings"
            )
        try:
            with path.open("rb") as stream:
                raw = stream.read(MAX_SOURCE_LIBRARY_BYTES + 1)
        except FileNotFoundError:
            for member_id in requested_ids:
                fingerprints[f"{source}:{member_id}"] = None
            continue
        except OSError as exc:
            raise SourceEvidenceUnavailableError(
                "source library cannot be read"
            ) from exc
        if len(raw) > MAX_SOURCE_LIBRARY_BYTES:
            raise SourceEvidenceUnavailableError(
                "source library exceeds its size limit"
            )
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceEvidenceUnavailableError(
                "source library has invalid data"
            ) from exc
        if not isinstance(data, dict):
            raise SourceEvidenceUnavailableError(
                "source library has an invalid structure"
            )

        if source == "known_speakers":
            inventory = data.get("speakers")
            if not isinstance(inventory, dict):
                raise SourceEvidenceUnavailableError(
                    "speaker library has an invalid structure"
                )
            for member_id in requested_ids:
                samples = inventory.get(member_id)
                if not isinstance(samples, list):
                    fingerprints[f"{source}:{member_id}"] = None
                    continue
                sample_ids = [
                    item.get("sample_id")
                    for item in samples
                    if isinstance(item, dict) and isinstance(item.get("sample_id"), str)
                ]
                if (
                    not sample_ids
                    or len(sample_ids) != len(samples)
                    or len(set(sample_ids)) != len(sample_ids)
                ):
                    raise SourceEvidenceUnavailableError(
                        "speaker sample identities are invalid"
                    )
                sample_ids.sort()
                digest = hashlib.sha256(":".join(sample_ids).encode()).hexdigest()
                fingerprints[f"{source}:{member_id}"] = {
                    "sample_ids": sample_ids,
                    "sample_count": len(sample_ids),
                    "evidence_digest": digest,
                }
            continue

        references = data.get("references", {})
        names = data.get("names", {})
        if not isinstance(references, dict) or not isinstance(names, dict):
            raise SourceEvidenceUnavailableError(
                "voice reference library has an invalid structure"
            )
        for member_id in requested_ids:
            ref = references.get(member_id)
            if ref is not None:
                if not isinstance(ref, dict) or not isinstance(
                    ref.get("provenance"), dict
                ):
                    raise SourceEvidenceUnavailableError(
                        "voice reference has invalid provenance"
                    )
                provenance_digest = hashlib.sha256(
                    json.dumps(ref["provenance"], sort_keys=True).encode()
                ).hexdigest()
                fingerprints[f"{source}:{member_id}"] = {
                    "provenance_digest": provenance_digest,
                    "state": ref.get("state", "pending"),
                }
            elif isinstance(names.get(member_id), str) and names[member_id]:
                name_digest = hashlib.sha256(
                    f"name:{names[member_id]}".encode()
                ).hexdigest()
                fingerprints[f"{source}:{member_id}"] = {
                    "provenance_digest": name_digest,
                    "state": "names_only",
                }
            else:
                fingerprints[f"{source}:{member_id}"] = None
    return fingerprints


def check_member_continuity(
    member: MemberRef, recordings_root: Path
) -> ContinuityStatus:
    """Check sample overlap or provenance continuity for one member."""
    root = Path(recordings_root).resolve()
    try:
        current = fingerprint_member(root, member.source, member.member_id)
    except SourceMemberMissingError:
        return ContinuityStatus.DISAPPEARED
    except SourceEvidenceUnavailableError:
        return ContinuityStatus.EVIDENCE_CONFLICT
    return member_continuity_from_evidence(member, current)


def member_continuity_from_evidence(
    member: MemberRef, current: dict | None
) -> ContinuityStatus:
    """Compare a member with a source snapshot already read by the caller."""
    if current is None:
        return ContinuityStatus.DISAPPEARED
    if member.source == "known_speakers":
        current_ids = set(current.get("sample_ids", []))
        original_ids = set(member.source_evidence.get("sample_ids", []))
        if not current_ids or not original_ids:
            return ContinuityStatus.DISAPPEARED
        if not (current_ids & original_ids):
            return ContinuityStatus.EVIDENCE_CONFLICT
        return ContinuityStatus.VALID
    if member.source == "voice_references":
        current_digest = current.get("provenance_digest", "")
        original_digest = member.source_evidence.get("provenance_digest", "")
        if not current_digest or not original_digest:
            return ContinuityStatus.EVIDENCE_CONFLICT
        if current_digest != original_digest:
            return ContinuityStatus.EVIDENCE_CONFLICT
        return ContinuityStatus.VALID
    return ContinuityStatus.EVIDENCE_CONFLICT
