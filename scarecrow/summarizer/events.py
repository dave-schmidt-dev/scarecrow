"""
Transcript event loading, participant/speaker-label extraction, token/context sizing.
"""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow import config

from .footer import log

# ---------------------------------------------------------------------------
# Token / context helpers
# ---------------------------------------------------------------------------


def _estimate_tokens(text: str) -> int:
    return max(1, len(text) // config.SUMMARIZER_CHARS_PER_TOKEN)


def _compute_ctx_size(input_tokens: int) -> int:
    needed = input_tokens + 500 + config.SUMMARIZER_OUTPUT_BUDGET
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
    return events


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
    try:
        from scarecrow.diarizer import label_events

        return label_events(events, session_dir, segment, segment_elapsed_offset)
    except Exception:
        log.debug("No diarization labels applied", exc_info=True)
        return events
