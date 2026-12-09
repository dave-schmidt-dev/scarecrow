"""Creation and reader rules for recording and automatic-report identities."""

from __future__ import annotations

import re

from scarecrow.summarizer.requests import safe_id

CAPTURE_DIR_NAME_PATTERN = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}"
    r"(?:_[a-z0-9-]{1,60})?(?:-(?:[2-9]|[1-9][0-9]))?\Z"
)
_RECORDING_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
_AUTOMATIC_REPORT_PREFIX = "auto-report-"


def is_capture_dir_name(value: object) -> bool:
    """Return whether ``value`` is valid for a newly created capture directory."""
    return (
        isinstance(value, str) and CAPTURE_DIR_NAME_PATTERN.fullmatch(value) is not None
    )


def is_recording_id(value: object) -> bool:
    """Return whether ``value`` is a safe recording identity accepted by readers."""
    return isinstance(value, str) and _RECORDING_ID.fullmatch(value) is not None


def require_recording_id(value: object) -> str:
    """Validate and return a recording identity without normalizing it."""
    if not isinstance(value, str) or not is_recording_id(value):
        raise ValueError("invalid_recording_id")
    return value


def automatic_report_intent_id(recording_id: str) -> str:
    """Build the stable automatic-report intent ID without hashing the recording ID."""
    recording_id = require_recording_id(recording_id)
    return safe_id(_AUTOMATIC_REPORT_PREFIX + recording_id)


def recording_id_from_intent_id(intent_id: str) -> str:
    """Recover the recording ID encoded in an automatic-report intent ID."""
    if not is_recording_id(intent_id) or not intent_id.startswith(
        _AUTOMATIC_REPORT_PREFIX
    ):
        raise ValueError("invalid_automatic_report_intent_id")
    return require_recording_id(intent_id[len(_AUTOMATIC_REPORT_PREFIX) :])
