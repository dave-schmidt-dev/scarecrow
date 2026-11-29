"""Bounded Settings commands for durable local speaker identities."""

from __future__ import annotations

from pathlib import Path

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.voice_reference_store import ReferenceError

from .people_catalog import (
    _MAX_ALIASES,
    _MAX_TEXT_BYTES,
    _bootstrap_catalog,
    _bounded_response,
    _catalog_people,
    _person_wire,
    _source_detail_map,
    _source_members,
)

_ACTIONS = {
    "people_list": set(),
    "people_edit": {
        "person_id",
        "preferred_name",
        "aliases",
        "suggestions_enabled",
        "expected_revision",
    },
    "people_preview": {"source_person_id", "target_person_id"},
    "people_merge": {
        "source_person_id",
        "target_person_id",
        "preview_digest",
        "confirmed",
    },
    "people_undo": {"person_id", "undo_revision", "confirmed"},
}
PEOPLE_ACTIONS = frozenset(_ACTIONS)


def _trusted_root(value: Path | str) -> Path:
    """Resolve the runtime-owned recordings root, never a request-supplied path."""
    root = Path(value).resolve()
    if not root.is_dir():
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "The recordings folder is unavailable."
        )
    return root


def _text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ReferenceError(f"{key} must be a non-empty string")
    value = value.strip()
    try:
        encoded_length = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ReferenceError(f"{key} must be valid UTF-8 text") from exc
    if encoded_length > _MAX_TEXT_BYTES:
        raise ReferenceError(f"{key} is too long")
    return value


def _aliases(payload: dict) -> list[str]:
    values = payload.get("aliases")
    if not isinstance(values, list) or len(values) > _MAX_ALIASES:
        raise ReferenceError("aliases must be a list with at most 32 entries")
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ReferenceError("each alias must be a string")
        cleaned = value.strip()
        if not cleaned:
            continue
        try:
            encoded_length = len(cleaned.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise ReferenceError("an alias must be valid UTF-8 text") from exc
        if encoded_length > _MAX_TEXT_BYTES:
            raise ReferenceError("an alias is too long")
        key = cleaned.casefold()
        if key not in seen:
            result.append(cleaned)
            seen.add(key)
    return result


def manage_people(recordings_root: Path | str, payload: dict, *, enabled: bool) -> dict:
    """Handle one exact-schema Settings request against the persistent owner."""
    from scarecrow.speaker_identities import get_identity_store

    action = payload.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise ReferenceError("unknown people action")
    if set(payload) - {"action"} != _ACTIONS[action]:
        raise ReferenceError(f"{action} takes unexpected or missing fields")
    root = _trusted_root(recordings_root)
    store = get_identity_store(root)
    if store is None:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "People settings are unavailable."
        )
    if action == "people_list":
        if enabled:
            _bootstrap_catalog(store, root)
        catalog = store.catalog()
        people = _catalog_people(catalog, root)
        undo = catalog["undo"]
        return _bounded_response(
            {
                "schema": "people_list_v1",
                "feature_capability": "saved_speaker_people_v1",
                "revision": catalog["revision"],
                "people": people,
                "undo_available": undo.get("available") is True,
                "undo_person_id": undo.get("person_id"),
            }
        )

    if not enabled:
        raise RuntimeCommandError(
            RuntimeErrorCode.UNAVAILABLE, "Voice settings are disabled."
        )

    if action == "people_edit":
        person_id = _text(payload, "person_id")
        name = _text(payload, "preferred_name")
        aliases = _aliases(payload)
        current = store.get_person(person_id)
        if (
            current is not None
            and current.preferred_name.casefold() != name.casefold()
            and all(
                alias.casefold() != current.preferred_name.casefold()
                for alias in aliases
            )
        ):
            aliases.append(current.preferred_name)
        suggestions = payload.get("suggestions_enabled")
        expected = payload.get("expected_revision")
        if type(suggestions) is not bool or type(expected) is not int or expected < 0:
            raise ReferenceError("suggestion setting and revision are invalid")
        store.edit_person(
            person_id,
            preferred_name=name,
            aliases=aliases,
            suggestions_enabled=suggestions,
            expected_revision=expected,
        )
        catalog = store.catalog()
        person_summary = next(
            person for person in catalog["people"] if person["person_id"] == person_id
        )
        source_details = _source_detail_map(_source_members(root))
        return _bounded_response(
            {
                "schema": "people_edit_v1",
                "revision": catalog["revision"],
                "person": _person_wire(
                    person_summary,
                    revision=catalog["revision"],
                    undo=catalog["undo"],
                    source_details=source_details,
                ),
            }
        )

    if action == "people_preview":
        source_id = _text(payload, "source_person_id")
        target_id = _text(payload, "target_person_id")
        # The source is absorbed into the target, which remains the survivor.
        preview = store.merge_preview(target_id, source_id)
        catalog = store.catalog()
        source_details = _source_detail_map(_source_members(root))
        merged = preview["merged"]
        source_summary = _person_wire(
            preview["person_2"],
            revision=catalog["revision"],
            undo=catalog["undo"],
            source_details=source_details,
        )
        target_summary = _person_wire(
            preview["person_1"],
            revision=catalog["revision"],
            undo=catalog["undo"],
            source_details=source_details,
        )
        return _bounded_response(
            {
                "schema": "people_preview_v1",
                "source_person_id": source_id,
                "target_person_id": target_id,
                "proposed_preferred_name": merged["preferred_name"],
                "proposed_aliases": merged["aliases"],
                "proposed_member_identities": [
                    f"{member['source']}:{member['member_id']}"
                    for member in merged["members"]
                ],
                "proposed_reference_count": (
                    source_summary["reference_count"]
                    + target_summary["reference_count"]
                ),
                "proposed_suggestions_enabled": merged["suggestions_enabled"],
                "source_summary": source_summary,
                "target_summary": target_summary,
                "preview_digest": preview["preview_digest"],
            }
        )

    if action == "people_merge":
        source_id = _text(payload, "source_person_id")
        target_id = _text(payload, "target_person_id")
        digest = _text(payload, "preview_digest")
        if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
            raise ReferenceError("preview digest must be a SHA-256 value")
        if payload.get("confirmed") is not True:
            raise ReferenceError("merge requires explicit confirmation")
        # Backend argument one survives; preserve the UI's source/target names.
        store.merge_confirm(target_id, source_id, digest, confirmed=True)
        catalog = store.catalog()
        summary = next(
            item for item in catalog["people"] if item["person_id"] == target_id
        )
        source_details = _source_detail_map(_source_members(root))
        return _bounded_response(
            {
                "schema": "people_merge_v1",
                "revision": catalog["revision"],
                "applied": True,
                "person": _person_wire(
                    summary,
                    revision=catalog["revision"],
                    undo=catalog["undo"],
                    source_details=source_details,
                ),
            }
        )

    person_id = _text(payload, "person_id")
    undo_revision = payload.get("undo_revision")
    if type(undo_revision) is not int or undo_revision < 0:
        raise ReferenceError("undo revision is invalid")
    if payload.get("confirmed") is not True:
        raise ReferenceError("undo requires explicit confirmation")
    result = store.undo_merge(
        person_id,
        undo_revision=undo_revision,
        confirmed=True,
    )
    catalog = store.catalog()
    return _bounded_response(
        {
            "schema": "people_undo_v1",
            "revision": catalog["revision"],
            "restored_person_ids": [
                result["restored_person_1"]["person_id"],
                result["restored_person_2"]["person_id"],
            ],
        }
    )
