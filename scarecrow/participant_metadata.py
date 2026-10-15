"""Per-recording participant identity and organization, never voice identity."""

from __future__ import annotations

import copy
import re
import uuid

FIELDS = {
    "participant_id",
    "revision",
    "member_id",
    "name",
    "home",
    "organization",
    "organizationRole",
}


def validate_participant(value: object) -> dict:
    """Validate a closed, typed metadata row without sanitizing away bad input."""
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError("invalid participant metadata fields")
    try:
        identity = uuid.UUID(value["participant_id"])
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("participant_id must be a UUID") from exc
    if str(identity) != value["participant_id"]:
        raise ValueError("participant UUID must be canonical")
    if type(value["revision"]) is not int or value["revision"] < 0:
        raise ValueError("invalid participant revision")
    if not isinstance(value["member_id"], str) or not re.fullmatch(
        r"ls:[1-9][0-9]*", value["member_id"]
    ):
        raise ValueError("invalid current roster member")
    if (
        not isinstance(value["name"], str)
        or not value["name"].strip()
        or len(value["name"]) > 80
    ):
        raise ValueError("invalid canonical participant name")
    if not isinstance(value["home"], str) or value["home"] not in {"mic", "sys", "any"}:
        raise ValueError("invalid participant home")
    org = value["organization"]
    if (
        not isinstance(org, str)
        or len(org) > 80
        or any(c in org for c in "\r\n\x00\v\f\x85\u2028\u2029")
    ):
        raise ValueError("organization must be one line of at most 80 characters")
    if not isinstance(value["organizationRole"], str) or value[
        "organizationRole"
    ] not in {"internal", "external", "absent"}:
        raise ValueError("invalid organization role")
    return copy.deepcopy(value)


def validate_metadata(value: object) -> dict:
    """Validate explicit associations to a source note and roster revision."""
    if not isinstance(value, dict) or set(value) != {
        "version",
        "note_sha256",
        "roster_revision",
        "participants",
    }:
        raise ValueError("invalid participant metadata envelope")
    if type(value["version"]) is not int or value["version"] != 1:
        raise ValueError("unsupported participant metadata version")
    if not isinstance(value["note_sha256"], str) or not re.fullmatch(
        r"[0-9a-f]{64}", value["note_sha256"]
    ):
        raise ValueError("invalid participant source note digest")
    if (
        not isinstance(value["roster_revision"], str)
        or not 1 <= len(value["roster_revision"]) <= 128
    ):
        raise ValueError("invalid roster revision")
    participants = value["participants"]
    if not isinstance(participants, list) or len(participants) > 12:
        raise ValueError("invalid participant list")
    rows = [validate_participant(row) for row in participants]
    for field in ("participant_id", "member_id"):
        if len({r[field] for r in rows}) != len(rows):
            raise ValueError("ambiguous participant association")
    return {**value, "participants": rows}


def linked_metadata(value, members, note_sha256, roster_revision):
    """Return only exact current links; mismatches invalidate associations."""
    if (
        value.get("note_sha256") != note_sha256
        or value.get("roster_revision") != roster_revision
    ):
        return []
    by_id = {m["id"]: m for m in members}
    return [
        copy.deepcopy(row)
        for row in value.get("participants", [])
        if row["member_id"] in by_id
        and (row["name"], row["home"])
        == (by_id[row["member_id"]]["name"], by_id[row["member_id"]]["home"])
    ]
