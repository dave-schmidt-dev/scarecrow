"""Validation and canonical comparison for saved Mic speaker preferences."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import unicodedata
from pathlib import Path

MAX_MIC_SPEAKER_DEFAULTS = 12
MAX_MIC_SPEAKER_NAME_LENGTH = 80
MAX_SESSION_START_BYTES = 16_384


def canonical_speaker_name(value: object) -> str | None:
    """Return a bounded comparison key for a human speaker name."""
    if not isinstance(value, str) or len(value) > MAX_MIC_SPEAKER_NAME_LENGTH:
        return None
    normalized = unicodedata.normalize("NFKC", value)
    if any(unicodedata.category(char) == "Cc" for char in normalized):
        return None
    display = " ".join(normalized.split())
    if not display or len(display) > MAX_MIC_SPEAKER_NAME_LENGTH:
        return None
    return display.casefold()


def is_generic_speaker_name(value: object) -> bool:
    """Whether a diarization placeholder can yield to a configured Mic name."""
    if not isinstance(value, str):
        return False
    normalized = " ".join(value.split()).casefold()
    return (
        normalized
        in {
            "unidentified",
            "mic speaker",
            "system speaker",
        }
        or re.fullmatch(r"speaker [0-9]+", normalized) is not None
    )


def normalize_mic_speaker_defaults(value: object) -> list[str]:
    """Validate a strict JSON name list and preserve first-seen display names."""
    if not isinstance(value, list):
        raise ValueError("mic_speaker_defaults must be a list of names")
    if len(value) > MAX_MIC_SPEAKER_DEFAULTS:
        raise ValueError(
            f"mic_speaker_defaults holds at most {MAX_MIC_SPEAKER_DEFAULTS} names"
        )

    result: list[str] = []
    seen: set[str] = set()
    for item in value:
        key = canonical_speaker_name(item)
        if key is None:
            raise ValueError("mic_speaker_defaults contains an invalid name")
        display = " ".join(unicodedata.normalize("NFKC", item).split())
        if key not in seen:
            seen.add(key)
            result.append(display)
    return result


def normalize_mic_speaker_default_identity(value: object) -> str:
    """Validate one explicit name used for the microphone's source fallback."""
    key = canonical_speaker_name(value)
    if key is None:
        raise ValueError("mic_speaker_default_identity must be one valid name")
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _read_session_start_event(session_dir: Path) -> dict | None:
    """Read the bounded, regular first transcript row without following links."""
    path = session_dir / "transcript.jsonl"
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return None
    try:
        descriptor = os.open(
            path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        with os.fdopen(descriptor, "rb", closefd=False) as transcript:
            line = transcript.readline(MAX_SESSION_START_BYTES + 1)
    except (OSError, ValueError):
        return None
    finally:
        os.close(descriptor)

    if len(line) > MAX_SESSION_START_BYTES or not line.endswith(b"\n"):
        return None
    try:
        event = json.loads(line)
        if isinstance(event, dict) and event.get("type") == "session_start":
            return event
    except (UnicodeError, ValueError):
        pass
    return None


def read_session_mic_speaker_defaults(session_dir: Path) -> tuple[str, ...]:
    """Read saved Mic preferences from the bounded first transcript row."""
    event = _read_session_start_event(session_dir)
    if event is None or "mic_speaker_defaults" not in event:
        return ()
    try:
        return tuple(normalize_mic_speaker_defaults(event["mic_speaker_defaults"]))
    except ValueError:
        return ()


def read_session_mic_speaker_default_identity(session_dir: Path) -> str | None:
    """Read only the new session-start identity; legacy preferences stay soft."""
    event = _read_session_start_event(session_dir)
    if event is None:
        return None
    value = event.get("mic_speaker_default_identity")
    if value is None:
        return None
    try:
        return normalize_mic_speaker_default_identity(value)
    except ValueError:
        return None


def select_high_library_name(matches, preferred_names=()) -> str | None:
    """Prefer a configured name only among unique, tied high-tier profiles."""
    if not matches or getattr(matches[0], "tier", None) != "high":
        return None
    best = matches[0]
    best_name = getattr(best, "name", None)
    if not isinstance(best_name, str):
        return None
    try:
        best_score = float(best.score)
    except (AttributeError, TypeError, ValueError):
        return best_name
    if not math.isfinite(best_score):
        return best_name

    for preferred_name in preferred_names:
        key = canonical_speaker_name(preferred_name)
        if key is None:
            continue
        profiles = [
            match
            for match in matches
            if canonical_speaker_name(getattr(match, "name", None)) == key
        ]
        if len(profiles) != 1:
            continue
        candidate = profiles[0]
        if getattr(candidate, "tier", None) != "high":
            continue
        try:
            score = float(candidate.score)
        except (AttributeError, TypeError, ValueError):
            continue
        if math.isfinite(score) and abs(best_score - score) <= 1e-6:
            name = getattr(candidate, "name", None)
            if isinstance(name, str):
                return name
    return best_name


# A ``low``-tier match (between the library's low and high thresholds, a
# "Possibly X" suggestion) names a voice only when it leads every other saved
# person by this much.
POSSIBLE_NAME_MARGIN = 0.10


def select_library_name(
    matches, preferred_names=(), *, allow_possible: bool = False
) -> str | None:
    """Name from a high-tier match, or a possible (``low`` tier) one that leads.

    Args:
        matches: Library matches, best first.
        preferred_names: Configured mic names preferred among tied high matches.
        allow_possible: Accept a ``low``-tier best match when it leads the best
            match of every other name by ``POSSIBLE_NAME_MARGIN``. Callers pass
            True only for voices built from several lines, never one embedding.

    Returns:
        The selected name, or None when no match is confident enough.
    """
    name = select_high_library_name(matches, preferred_names)
    if name is not None or not allow_possible or not matches:
        return name
    best = matches[0]
    best_name = getattr(best, "name", None)
    if getattr(best, "tier", None) != "low" or not isinstance(best_name, str):
        return None
    key = canonical_speaker_name(best_name)
    try:
        best_score = float(best.score)
        runner_up = max(
            (
                float(match.score)
                for match in matches[1:]
                if canonical_speaker_name(getattr(match, "name", None)) != key
            ),
            default=float("-inf"),
        )
    except (AttributeError, TypeError, ValueError):
        return None
    if not math.isfinite(best_score) or best_score - runner_up < POSSIBLE_NAME_MARGIN:
        return None
    return best_name
