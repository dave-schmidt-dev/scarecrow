"""Validation and canonical comparison for saved Mic speaker preferences."""

from __future__ import annotations

import json
import math
import os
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


def read_session_mic_speaker_defaults(session_dir: Path) -> tuple[str, ...]:
    """Read a bounded, regular first transcript row; fail closed for old data."""
    path = session_dir / "transcript.jsonl"
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if nofollow is None:
        return ()
    try:
        descriptor = os.open(
            path, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
        )
    except OSError:
        return ()
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return ()
        with os.fdopen(descriptor, "rb", closefd=False) as transcript:
            line = transcript.readline(MAX_SESSION_START_BYTES + 1)
    except (OSError, ValueError):
        return ()
    finally:
        os.close(descriptor)

    if len(line) > MAX_SESSION_START_BYTES or not line.endswith(b"\n"):
        return ()
    try:
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("type") != "session_start":
            return ()
        if "mic_speaker_defaults" not in event:
            return ()
        return tuple(normalize_mic_speaker_defaults(event["mic_speaker_defaults"]))
    except (UnicodeError, ValueError):
        return ()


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
