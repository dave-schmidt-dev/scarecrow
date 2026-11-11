"""Verified generated identities in review rows; prose never establishes identity."""

from __future__ import annotations

import json
import os
from pathlib import Path

from scarecrow.session_layout import SUMMARY_VERSIONS, recording_of_state_entry
from scarecrow.summarizer.requests import digest
from scarecrow.summarizer.versions import _read_regular, read_summary_version

from .evidence import AdmissionEvidence
from .models import VersionIdentity
from .storage import read_artifact

IDENTITY_FIELDS = ("item_id", "item_binding", "kind", "section")
VERIFIED_FIELDS = (*IDENTITY_FIELDS, "text", "owner", "done")


def generated_rows(path: Path) -> list[dict] | None:
    """Read only a verified immutable bundle; absence is the ordinary uncited path."""
    path = Path(path)
    if path.name != "summary.md":
        return None
    bundle_root = path.parent.parent
    if bundle_root.name != SUMMARY_VERSIONS.name:  # layout-ok: name: bundle detection
        return None
    session = recording_of_state_entry(bundle_root)
    version = read_summary_version(session, path.parent.name)
    if "citations.json" not in version.manifest["artifacts"]:
        return None
    raw = _read_regular(path.parent / "input.json")
    admission = json.loads(raw)
    evidence = AdmissionEvidence.from_admission(
        admission["rich_transcript"]["recording_key"], raw
    )
    expected = VersionIdentity(
        evidence.identity, version.version_id, digest(version.summary_bytes)
    )
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        artifact = read_artifact(
            fd,
            expected=expected,
            evidence=evidence,
            summary_bytes=version.summary_bytes,
        )
    finally:
        os.close(fd)
    if artifact is None:
        raise ValueError("citation_artifact_missing")
    binding = {
        "version_id": version.version_id,
        "manifest_digest": digest(version.manifest_json),
        "summary_digest": digest(version.summary_bytes),
        "input_digest": evidence.identity.input_digest,
        "admission_digest": evidence.identity.admission_digest,
    }
    return [
        {
            "text": item.text,
            "owner": item.owner,
            "source": "generated",
            "done": item.done,
            "item_id": item.item_id,
            "item_binding": dict(binding),
            "kind": item.kind,
            "section": item.section,
        }
        for item in artifact.items
        if item.section == "action_items"
    ]


def without_identity(row):
    """Keep the user's row while discarding its unsupported generated identity."""
    return {key: value for key, value in row.items() if key not in IDENTITY_FIELDS}


def submitted_identity(item, current):
    """Retain only an explicit ID whose complete fields and version binding match."""
    if type(item) is not dict or not all(key in item for key in VERIFIED_FIELDS):
        return None
    matches = [row for row in current if row.get("item_id") == item["item_id"]]
    if len(matches) != 1:
        return None
    prior = matches[0]
    return (
        dict(prior)
        if all(
            type(item[key]) is type(prior[key]) and item[key] == prior[key]
            for key in VERIFIED_FIELDS
        )
        else None
    )


def bind_rows(rows, path):
    """Drop metadata when a human or targeted version replaces the bound parent."""
    current = generated_rows(path) or []
    return [submitted_identity(row, current) or without_identity(row) for row in rows]


def unchanged_rows(rows, path) -> bool:
    """Avoid a formatting-only child only when every ordered generated row verifies."""
    current = generated_rows(path)
    return (
        current is not None
        and len(rows) == len(current)
        and all(
            submitted_identity(row, [prior]) is not None
            for row, prior in zip(rows, current, strict=True)
        )
    )


def collect_rows(task_root, path, *, explicit):
    """Seed directly from generated objects; legacy candidates remain uncited."""
    from scarecrow.review_rows import task_line, task_row
    from scarecrow.task_review import collect_task_candidates

    generated = generated_rows(path)
    if generated is None:
        return [
            task_row(
                item["text"],
                "explicit" if "explicit" in item["sources"] else "generated",
            )
            for item in collect_task_candidates(task_root, path, explicit=explicit)
        ]
    if not explicit:
        return generated
    from scarecrow.task_review import _extract_explicit_task_notes

    result, retained = [], list(generated)
    for note in _extract_explicit_task_notes(task_root):
        row = task_row(note["text"], "explicit")
        matches = [r for r in retained if task_line(r) == task_line(row)]
        if len(matches) == 1:
            # Identity comes directly from the verified object. The note only
            # labels its origin for the existing correction-round policy.
            original = matches[0]
            retained[retained.index(original)] = {**original, "source": "explicit"}
        else:
            result.append(row)
    return [*result, *retained]
