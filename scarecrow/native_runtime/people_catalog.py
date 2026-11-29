"""Bounded, read-only source discovery for durable local speaker identities."""

from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.speaker_library import SpeakerLibrary

_MAX_TEXT_BYTES = 128
_MAX_ALIASES = 32
_MAX_PEOPLE = 1_000
_MAX_MEMBERS_PER_PERSON = 100
_MAX_SOURCE_FILE_BYTES = 16 * 1024 * 1024
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def _fits_text(value: str, limit: int) -> bool:
    try:
        return len(value.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        return False


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    """Reject duplicate JSON keys in the legacy local reference file."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _source_members(root: Path) -> list[tuple[str, str, str, int, str]]:
    """Read names and stable member keys from both existing local libraries."""
    voice_path = root / "voice_references.json"
    try:
        info = voice_path.lstat()
    except FileNotFoundError:
        info = None
    if info is not None and (
        not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_SOURCE_FILE_BYTES
    ):
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved voice references exceed the supported local size.",
        )

    library = SpeakerLibrary.load(root / "known_speakers.json")
    if not library.available:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved speaker library could not be read safely.",
        )
    stats = library.stats()
    sample_counts = stats.get("samples_per_speaker", {})
    identities = stats.get("identities", {})
    if not isinstance(sample_counts, dict) or len(sample_counts) > _MAX_PEOPLE:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved speaker catalog is larger than Settings can show.",
        )
    known: list[tuple[str, str, str, int, str]] = []
    for member_id, count in sample_counts.items():
        if not isinstance(member_id, str) or not isinstance(count, int) or count < 1:
            continue
        record = identities.get(member_id, {}) if isinstance(identities, dict) else {}
        name = record.get("name", member_id) if isinstance(record, dict) else member_id
        if isinstance(name, str) and name.strip():
            if not _fits_text(member_id, _MAX_TEXT_BYTES) or not _fits_text(
                name, _MAX_TEXT_BYTES
            ):
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE,
                    "A saved speaker identity exceeds the supported Settings limits.",
                )
            known.append(
                ("known_speakers", member_id, name.strip(), count, "legacy_samples")
            )

    if info is None:
        raw_references = {"names": {}, "references": {}}
    else:
        try:
            raw_bytes = voice_path.read_bytes()
            if len(raw_bytes) > _MAX_SOURCE_FILE_BYTES:
                raise ValueError("source file exceeds size bound")
            raw_references = json.loads(
                raw_bytes.decode("utf-8"), object_pairs_hook=_unique_object
            )
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "The saved voice references could not be read safely.",
            ) from exc
        if (
            not isinstance(raw_references, dict)
            or set(raw_references)
            - {"names", "references", "colors", "removed", "prefs", "revision"}
            or not isinstance(raw_references.get("names"), dict)
            or not isinstance(raw_references.get("references"), dict)
        ):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "The saved voice references use an unsupported format.",
            )

    names = raw_references["names"]
    references = raw_references["references"]
    if not all(isinstance(key, str) for key in names) or not all(
        isinstance(key, str) for key in references
    ):
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved voice references use an unsupported format.",
        )
    for label, name in names.items():
        if (
            not isinstance(name, str)
            or not name.strip()
            or not _fits_text(label, _MAX_TEXT_BYTES)
            or not _fits_text(name, _MAX_TEXT_BYTES)
        ):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "The saved voice references use unsupported identity metadata.",
            )
    for label, reference in references.items():
        if (
            not isinstance(reference, dict)
            or not isinstance(reference.get("name"), str)
            or not reference["name"].strip()
            or not isinstance(reference.get("state"), str)
            or reference.get("state") not in {"active", "pending"}
            or not _fits_text(label, _MAX_TEXT_BYTES)
            or not _fits_text(reference["name"], _MAX_TEXT_BYTES)
        ):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "The saved voice references use unsupported identity metadata.",
            )
    if len(names) > _MAX_PEOPLE or len(references) > _MAX_PEOPLE:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved voice catalog is larger than Settings can show.",
        )

    reference_labels = set(names) | set(references)
    if len(reference_labels) + len(known) > _MAX_PEOPLE:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved speaker catalog is larger than Settings can show.",
        )
    voice_references: list[tuple[str, str, str, int, str]] = []
    for member_id in sorted(reference_labels):
        if (
            not isinstance(member_id, str)
            or not member_id.strip()
            or not _fits_text(member_id, _MAX_TEXT_BYTES)
        ):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "A saved voice identity exceeds the supported Settings limits.",
            )
        reference = references.get(member_id, {})
        name = names.get(member_id)
        if not isinstance(name, str) or not name.strip():
            name = reference.get("name") if isinstance(reference, dict) else None
        if isinstance(name, str) and name.strip():
            if not _fits_text(name, _MAX_TEXT_BYTES):
                raise RuntimeCommandError(
                    RuntimeErrorCode.UNAVAILABLE,
                    "A saved voice identity exceeds the supported Settings limits.",
                )
            status = (
                reference.get("state", "names_only")
                if isinstance(reference, dict)
                else "names_only"
            )
            count = int(status in {"active", "pending"})
            voice_references.append(
                ("voice_references", member_id, name.strip(), count, status)
            )
    return known + voice_references


def _source_detail_map(
    source_members: list[tuple[str, str, str, int, str]],
) -> dict[tuple[str, str], tuple[int, str]]:
    """Map source members to current persisted counts and display states."""
    return {
        (source, member_id): (count, status)
        for source, member_id, _name, count, status in source_members
    }


def _person_wire(
    summary: dict,
    *,
    revision: int,
    undo: dict,
    source_details: dict[tuple[str, str], tuple[int, str]],
) -> dict:
    members = summary.get("members", [])
    aliases = summary.get("aliases", [])
    if (
        not isinstance(members, list)
        or len(members) > _MAX_MEMBERS_PER_PERSON
        or not isinstance(aliases, list)
        or len(aliases) > _MAX_ALIASES
    ):
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "A saved person exceeds the supported Settings limits.",
        )
    member_ids: list[str] = []
    reference_details: list[dict] = []
    for member in members:
        source = member.get("source") if isinstance(member, dict) else None
        member_id = member.get("member_id") if isinstance(member, dict) else None
        if (
            source not in {"known_speakers", "voice_references"}
            or not isinstance(member_id, str)
            or not member_id
            or len(member_id.encode("utf-8")) > _MAX_TEXT_BYTES
        ):
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "A saved person has invalid source identity metadata.",
            )
        member_key = f"{source}:{member_id}"
        member_ids.append(member_key)
        historical_count = member.get("sample_count", 0)
        if type(historical_count) is not int or historical_count < 0:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "A saved person has invalid reference metadata.",
            )
        count, current_status = source_details.get((source, member_id), (0, "unknown"))
        continuity = member.get("continuity_status", "unknown")
        status = (
            continuity
            if continuity in {"disappeared", "evidence_conflict"}
            else current_status
        )
        if not isinstance(status, str) or status not in {
            "active",
            "pending",
            "names_only",
            "unknown",
            "legacy_samples",
            "valid",
            "disappeared",
            "evidence_conflict",
            "available",
        }:
            raise RuntimeCommandError(
                RuntimeErrorCode.UNAVAILABLE,
                "A saved person has invalid reference metadata.",
            )
        reference_details.append(
            {
                "source": source,
                "member_id": member_id,
                "reference_id": hashlib.sha256(member_key.encode()).hexdigest()[:12],
                "status": status,
                "reference_count": count,
            }
        )
    reference_count = sum(item["reference_count"] for item in reference_details)
    can_undo = bool(
        undo
        and undo.get("person_id") == summary.get("person_id")
        and undo.get("available") is True
    )
    values = (summary.get("person_id"), summary.get("preferred_name"), *aliases)
    if any(
        not isinstance(value, str)
        or not value.strip()
        or not _fits_text(value, _MAX_TEXT_BYTES)
        for value in values
    ) or any(not _fits_text(value, 2 * _MAX_TEXT_BYTES) for value in member_ids):
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "Saved people metadata exceeds the supported display limits.",
        )
    return {
        "person_id": summary["person_id"],
        "preferred_name": summary["preferred_name"],
        "aliases": aliases,
        "member_identities": member_ids,
        "references": reference_details,
        "reference_count": reference_count,
        "suggestions_enabled": summary["suggestions_enabled"],
        "can_undo": can_undo,
        "undo_revision": undo.get("undo_revision") if can_undo else None,
        "revision": revision,
    }


def _bootstrap_catalog(store, root: Path) -> None:
    """Materialize each discovered source identity once, never merging by name."""
    from scarecrow.speaker_identity_model import fingerprint_member

    members = _source_members(root)
    rows = [
        {
            "source": source,
            "member_id": member_id,
            "preferred_name": name,
            "expected_evidence": fingerprint_member(root, source, member_id),
        }
        for source, member_id, name, _count, _status in members
    ]
    if rows:
        store.ensure_members(rows)


def _catalog_people(catalog: dict, root: Path) -> list[dict]:
    revision = catalog["revision"]
    undo = catalog["undo"]
    source_members = _source_members(root)
    source_details = _source_detail_map(source_members)
    people = [
        _person_wire(
            person,
            revision=revision,
            undo=undo,
            source_details=source_details,
        )
        for person in catalog["people"]
    ]
    linked = {
        (member["source"], member["member_id"])
        for person in catalog["people"]
        for member in person.get("members", [])
    }
    for source, member_id, name, count, _status in source_members:
        if (source, member_id) in linked:
            continue
        person_id = str(uuid5(NAMESPACE_URL, f"scarecrow-person:{source}:{member_id}"))
        people.append(
            {
                "person_id": person_id,
                "preferred_name": name,
                "aliases": [],
                "member_identities": [f"{source}:{member_id}"],
                "references": [
                    {
                        "source": source,
                        "member_id": member_id,
                        "reference_id": hashlib.sha256(
                            f"{source}:{member_id}".encode()
                        ).hexdigest()[:12],
                        "status": "available",
                        "reference_count": count,
                    }
                ],
                "reference_count": count,
                "suggestions_enabled": True,
                "can_undo": False,
                "undo_revision": None,
                "revision": revision,
            }
        )
    if len(people) > _MAX_PEOPLE:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved speaker catalog is larger than Settings can show.",
        )
    return people


def _bounded_response(payload: dict) -> dict:
    """Reject oversized replies instead of silently truncating identities."""
    size = len(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    if size > _MAX_RESPONSE_BYTES:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE,
            "The saved speaker catalog is too large to send to Settings.",
        )
    return payload
