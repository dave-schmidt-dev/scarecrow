"""Transcript JSONL reading and segment offset extraction."""

from __future__ import annotations

import json
from pathlib import Path

# ---------------------------------------------------------------------------
# JSONL reader (standalone — no scarecrow imports needed beyond config)
# ---------------------------------------------------------------------------


def read_events(transcript_path: Path) -> list[dict]:
    """Read events from a transcript.jsonl file."""
    events: list[dict] = []
    with transcript_path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


# ---------------------------------------------------------------------------
# Segment elapsed offsets
# ---------------------------------------------------------------------------


def _extract_segment_offsets(events: list[dict], n_segments: int) -> list[int]:
    """Extract the elapsed offset for each segment.

    Segment 1 offset is always 0.  Segment N offset is the elapsed value
    from the segment_boundary event where segment == N.
    """
    offsets = [0]
    for event in events:
        if event.get("type") == "segment_boundary":
            offsets.append(int(event.get("elapsed", 0)))
    # Pad if fewer boundaries than expected
    while len(offsets) < n_segments:
        offsets.append(offsets[-1] if offsets else 0)
    return offsets[:n_segments]
