"""Wrap-up timer evaluation, transcript tail reading, and closing-phrase cues."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from scarecrow.agenda import (
    AgendaDocument,
    CoverageStore,
    uncovered_priority,
    validate,
    wrap_up_due,
)

__all__ = [
    "CLOSING_PHRASES",
    "CLOSING_WINDOW_SECONDS",
    "MAX_REASONS",
    "MAX_TAIL_BYTES",
    "MIN_CLOSING_ELAPSED_SECONDS",
    "REASON_PHRASE",
    "REASON_TIME",
    "TRANSCRIPT_FILENAME",
    "WRAPUP_INTERVAL_SECONDS",
    "closing_cue",
    "evaluate",
    "recent_lines",
]

MAX_TAIL_BYTES = 64 * 1024
MIN_CLOSING_ELAPSED_SECONDS = 600.0
CLOSING_WINDOW_SECONDS = 120.0
WRAPUP_INTERVAL_SECONDS = 15.0
MAX_REASONS = 8
REASON_TIME = "time"
REASON_PHRASE = "phrase"
TRANSCRIPT_FILENAME = "transcript.jsonl"

CLOSING_PHRASES: tuple[str, ...] = (
    "wrap up",
    "wrapping up",
    "anything else before we",
    "that's all for today",
    "that is all for today",
    "we're out of time",
    "we are out of time",
    "running out of time",
    "thanks everyone",
    "thank you everyone",
    "talk next week",
    "see you next week",
    "call it a day",
)


def _build_closing_pattern(phrases: tuple[str, ...]) -> re.Pattern[str]:
    """Compile a case-insensitive word-boundary regex for closing phrases."""
    alternatives: list[str] = []
    for phrase in phrases:
        tokens = [re.escape(part) for part in phrase.split()]
        alternatives.append(r",?\s+".join(tokens))
    return re.compile(r"\b(?:" + "|".join(alternatives) + r")\b", re.IGNORECASE)


_CLOSING_PATTERN = _build_closing_pattern(CLOSING_PHRASES)


def _finite_nonneg(value: object) -> float | None:
    """Return ``float(value)`` when finite and non-negative, else ``None``."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def _normalize_reasons(raw: object) -> list[str]:
    """Return deduplicated non-empty string reason names capped at ``MAX_REASONS``."""
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        return []
    reasons = dict.fromkeys(
        item for item in raw if isinstance(item, str) and 0 < len(item) <= 64
    )
    return list(reasons)[:MAX_REASONS]


def recent_lines(session_dir: Path | str) -> list[tuple[float, str]]:
    """Read at most the last 64 KiB of ``transcript.jsonl`` as ``(elapsed, text)``.

    Only whole lines (terminated by ``\\n``, and dropping any partial leading
    line when seeking past byte 0) are parsed. Non-transcript events, malformed
    JSON lines, and entries with invalid ``elapsed`` or ``text`` are skipped.
    """
    path = Path(session_dir) / TRANSCRIPT_FILENAME
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
            return []
        offset = max(0, info.st_size - MAX_TAIL_BYTES)
        os.lseek(fd, offset, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = MAX_TAIL_BYTES
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return []
    finally:
        os.close(fd)

    if offset > 0:
        first_nl = data.find(b"\n")
        if first_nl == -1:
            return []
        data = data[first_nl + 1 :]

    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return []
    data = data[:last_nl]

    results: list[tuple[float, str]] = []
    for raw_line in data.split(b"\n"):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if not isinstance(event, dict) or event.get("type") != "transcript":
            continue
        text = event.get("text")
        if not isinstance(text, str):
            continue
        elapsed = _finite_nonneg(event.get("elapsed", 0.0))
        if elapsed is None:
            continue
        results.append((elapsed, text))
    return results


def _unpack_line(raw: object) -> tuple[float, str] | None:
    """Extract ``(elapsed, text)`` from a tuple, sequence, mapping, or object."""
    elapsed_raw: object = None
    text_raw: object = None
    if isinstance(raw, Mapping):
        elapsed_raw = raw.get("elapsed")
        text_raw = raw.get("text")
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes, bytearray)):
        if len(raw) == 2:
            elapsed_raw, text_raw = raw[0], raw[1]
        elif len(raw) >= 3:
            elapsed_raw, text_raw = raw[1], raw[2]
        else:
            return None
    else:
        elapsed_raw = getattr(raw, "elapsed", None)
        text_raw = getattr(raw, "text", None)

    if not isinstance(text_raw, str):
        return None
    elapsed = _finite_nonneg(elapsed_raw)
    if elapsed is None:
        return None
    return elapsed, text_raw


def closing_cue(lines: Iterable[object]) -> bool:
    """Return True when a recent line matches a closing phrase past 600 s.

    Requires the latest line's ``elapsed`` to be at least
    :data:`MIN_CLOSING_ELAPSED_SECONDS` (600 s) and at least one line within
    :data:`CLOSING_WINDOW_SECONDS` (120 s) of the latest to match
    :data:`CLOSING_PHRASES` case-insensitively on word boundaries.
    """
    parsed: list[tuple[float, str]] = []
    for raw in lines:
        item = _unpack_line(raw)
        if item is not None:
            parsed.append(item)
    if not parsed:
        return False

    latest = max(elapsed for elapsed, _text in parsed)
    if latest < MIN_CLOSING_ELAPSED_SECONDS:
        return False

    window_start = latest - CLOSING_WINDOW_SECONDS
    for elapsed, text in parsed:
        if elapsed < window_start:
            continue
        normalized = text.replace("\u2018", "'").replace("\u2019", "'")
        if _CLOSING_PATTERN.search(normalized):
            return True
    return False


def evaluate(
    document: AgendaDocument | Mapping[str, object],
    states: Mapping[str, object] | None,
    coverage_store: CoverageStore,
    now: float,
    lines: Iterable[object] = (),
) -> dict[str, object]:
    """Evaluate wrap-up reasons, uncovered priority items, and horizon lag.

    Adds ``"time"`` when :func:`scarecrow.agenda.wrap_up_due` holds and
    ``"phrase"`` when :func:`closing_cue` holds, each only when at least one
    priority item remains uncovered, recorded idempotently via
    ``coverage_store.add_reason``.
    """
    doc = document if isinstance(document, AgendaDocument) else validate(document)
    uncovered = uncovered_priority(doc, {} if states is None else states)
    now_val = _finite_nonneg(now)
    if now_val is None:
        now_val = 0.0

    if uncovered:
        if wrap_up_due(now_val, doc.planned_end):
            coverage_store.add_reason(REASON_TIME)
        if closing_cue(lines):
            coverage_store.add_reason(REASON_PHRASE)

    cov = coverage_store.load()
    reasons_fired = _normalize_reasons(cov.get("reasons_fired"))
    horizon_elapsed = _finite_nonneg(cov.get("horizon_elapsed", 0.0))
    if horizon_elapsed is None:
        horizon_elapsed = 0.0
    horizon_lag_seconds = max(0.0, now_val - horizon_elapsed)
    return {
        "reasons_fired": reasons_fired,
        "uncovered": uncovered,
        "horizon_lag_seconds": horizon_lag_seconds,
    }
