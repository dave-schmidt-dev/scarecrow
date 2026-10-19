"""Closed, bounded report definitions; no executable custom template content."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_export.render import canonical, sha256
from scarecrow.recording_export.storage import _regular

MAX_TEMPLATE_BYTES = 16384
_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_BUILTINS = (
    (
        "meeting-report",
        "Meeting Report",
        (
            ("summary", "Executive Summary"),
            ("topics", "Key Discussion Topics & Strategic Insights"),
            ("open_items", "Open Items"),
            ("cadence", "Meeting Cadence"),
        ),
    ),
    (
        "brief-recap",
        "Brief Recap",
        (("summary", "Recap"), ("open_items", "Next Steps")),
    ),
    (
        "decisions-actions",
        "Decisions and Actions",
        (("decisions", "Decisions"), ("actions", "Actions")),
    ),
    (
        "external-call",
        "External Call",
        (
            ("summary", "Call Summary"),
            ("topics", "Discussion"),
            ("open_items", "Follow-up"),
        ),
    ),
)


log = logging.getLogger(__name__)


def _text(value, limit):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value.encode()) > limit
        or any(ord(c) < 32 for c in value)
    ):
        raise ValueError("invalid_report_template_text")
    return value


def validate_report_template(value):
    """Return detached canonical data after rejecting unknown/coerced fields."""
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "id",
        "label",
        "sections",
    }:
        raise ValueError("invalid_report_template_fields")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ValueError("unsupported_report_template")
    if not isinstance(value["id"], str) or not _ID.fullmatch(value["id"]):
        raise ValueError("invalid_report_template_id")
    _text(value["label"], 80)
    sections = value["sections"]
    if not isinstance(sections, list) or not 1 <= len(sections) <= 8:
        raise ValueError("report_section_capacity")
    ids = set()
    for section in sections:
        if not isinstance(section, dict) or set(section) != {"id", "title"}:
            raise ValueError("invalid_report_section")
        identifier = section["id"]
        if (
            not isinstance(identifier, str)
            or not _ID.fullmatch(identifier)
            or identifier in ids
        ):
            raise ValueError("invalid_report_section_id")
        ids.add(identifier)
        _text(section["title"], 100)
    raw = canonical(value)
    if len(raw) > MAX_TEMPLATE_BYTES:
        raise ValueError("report_template_capacity")
    return json.loads(raw)


def builtins():
    """Return independent default definitions in stable display order."""
    return [
        validate_report_template(
            {
                "schema_version": 1,
                "id": identifier,
                "label": label,
                "sections": [{"id": key, "title": title} for key, title in sections],
            }
        )
        for identifier, label, sections in _BUILTINS
    ]


def load_templates(root: Path):
    """Read at most sixteen contained JSON custom files; never execute templates.

    A custom file that is not a regular, valid, uniquely identified template is
    skipped with a warning naming the file, so one bad file never hides the
    built-ins or the other custom templates (round-2 audit C15).
    """
    result = builtins()
    directory = Path(root) / ".report-templates"
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return result
    try:
        names = sorted(os.listdir(fd))
        if len(names) > 16:
            raise ValueError("report_custom_template_capacity")
        ids = {item["id"] for item in result}
        for name in names:
            try:
                if not name.endswith(".json") or "/" in name:
                    raise ValueError("invalid_report_template_file")
                value = validate_report_template(
                    json.loads(_regular(fd, name, MAX_TEMPLATE_BYTES))
                )
                if value["id"] in ids:
                    raise ValueError("report_template_id_collision")
            except (OSError, ValueError, RecordingDocumentError) as exc:
                log.warning(
                    "Skipped custom report template %r: %s", name, type(exc).__name__
                )
                continue
            ids.add(value["id"])
            result.append(value)
        return result
    finally:
        os.close(fd)


def template_digest(template):
    """Identify exact validated template bytes."""
    return sha256(canonical(validate_report_template(template)))
