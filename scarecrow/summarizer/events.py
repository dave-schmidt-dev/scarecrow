"""
Transcript event loading, participant/speaker-label extraction, token/context sizing.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from scarecrow import config

from .footer import log

# Owned here so backends can bind heuristics without an events -> backends cycle.
_token_heuristics: ContextVar[tuple[int, int] | None] = ContextVar(
    "scarecrow_token_heuristics", default=None
)


@contextmanager
def bind_token_heuristics(values: tuple[int, int] | None):
    """Scope admitted (chars-per-token, output-budget) values to one worker."""
    if values is not None:
        chars, budget = values
        if (
            type(chars) is not int
            or not 0 < chars <= 1024
            or type(budget) is not int
            or not 0 < budget <= 524288
        ):
            raise ValueError("Invalid token heuristics")
    token = _token_heuristics.set(values)
    try:
        yield
    finally:
        _token_heuristics.reset(token)


# ---------------------------------------------------------------------------
# Token / context helpers
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    admitted = _token_heuristics.get()
    chars = admitted[0] if admitted is not None else config.SUMMARIZER_CHARS_PER_TOKEN
    return max(1, len(text) // chars)


def _compute_ctx_size(input_tokens: int) -> int:
    admitted = _token_heuristics.get()
    budget = admitted[1] if admitted is not None else config.SUMMARIZER_OUTPUT_BUDGET
    needed = input_tokens + 500 + budget
    result = needed
    result = ((result + 1023) // 1024) * 1024
    result = min(result, 524288)  # 512K hard cap
    return result


# ---------------------------------------------------------------------------
# Transcript reading & prompt construction
# ---------------------------------------------------------------------------


def _read_events(transcript_path: Path) -> list[dict]:
    events: list[dict] = []
    with transcript_path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                log.warning(
                    "Skipping malformed JSON at %s line %d", transcript_path, lineno
                )
    from scarecrow.recording_document_projection import project_events
    from scarecrow.recording_voice_assignments import consumer_projection

    projection = consumer_projection(transcript_path.parent)
    return project_events(events, projection) if projection else events


_IGNORED_EVENT_TYPES = frozenset(
    {
        "session_start",
        "session_end",
        "recording_start",
        "warning",
        "segment_boundary",
    }
)


def _extract_participants(events: list[dict]) -> list[str]:
    """Extract speaker names from SPEAKERS notes."""
    names: list[str] = []
    seen: set[str] = set()
    for ev in events:
        name = ev.get("speaker")
        if isinstance(name, str) and name.strip() and name.casefold() not in seen:
            names.append(name)
            seen.add(name.casefold())
    for ev in events:
        if ev.get("type") != "note" or ev.get("tag", "").upper() != "SPEAKERS":
            continue
        text = ev.get("text", "")
        # Parse "mic:Name1,Name2 sys:Name3,Name4"
        for part in text.split():
            if ":" in part:
                _, speaker_list = part.split(":", 1)
                for name in speaker_list.split(","):
                    name = name.strip()
                    if name and name.lower() not in seen:
                        seen.add(name.lower())
                        names.append(name)
    return names


def _apply_speaker_labels(
    events: list[dict], session_dir: Path, segment: int, segment_elapsed_offset: int = 0
) -> list[dict]:
    """Apply speaker labels from diarization sidecars if available."""
    from scarecrow.recording_document import RecordingDocumentError

    try:
        from scarecrow.diarizer import label_events

        return label_events(events, session_dir, segment, segment_elapsed_offset)
    except RecordingDocumentError:
        raise
    except Exception:
        log.debug("No diarization labels applied", exc_info=True)
        return events
