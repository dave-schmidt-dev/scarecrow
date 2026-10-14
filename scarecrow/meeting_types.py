"""Allowlisted per-session meeting types and their summary priorities."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

MEETING_TYPES = frozenset({"general", "class", "work"})

_SUMMARY_POLICIES = {
    "class": (
        "Prioritize tests, exams, quizzes, homework, key dates, requirements, "
        "terms and definitions, examples, and study material. Include only "
        "explicit facts, owners, and dates; do not invent homework, tasks, "
        "dates, or requirements."
    ),
    "work": (
        "Prioritize decisions, tasks, owners, deadlines, blockers, dependencies, "
        "and coordination. Include only explicit facts, owners, and dates; do "
        "not invent tasks, owners, or deadlines."
    ),
}


def normalize_meeting_type(value: object | None, *, strict: bool = False) -> str:
    """Return a canonical allowlisted value, defaulting missing/unknown to General.

    Strict callers reject unknown values before admitting a new capture. Readers
    of historical session events use the default behavior so old recordings stay
    on the original General summary behavior.
    """
    if value is None:
        return "general"
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in MEETING_TYPES:
            return normalized
    if strict:
        raise ValueError("meeting_type must be one of: general, class, work")
    return "general"


def meeting_type_from_events(events: Iterable[object]) -> str:
    """Read the immutable type from the first session-start event, if present."""
    for event in events:
        if not isinstance(event, Mapping) or event.get("type") != "session_start":
            continue
        return normalize_meeting_type(event.get("meeting_type"))
    return "general"


def summary_policy(meeting_type: object | None) -> str:
    """Return explicit summary priorities for a meeting type; General adds none."""
    return _SUMMARY_POLICIES.get(normalize_meeting_type(meeting_type), "")
