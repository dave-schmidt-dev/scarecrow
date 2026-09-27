"""
SegmentResult/BaselineFile TypedDicts, the PortAudio chunk-size constant, and M:SS-style
duration/offset formatting shared by the replay loop, reference generation, and baseline
reporting.
"""

from __future__ import annotations

from typing import TypedDict

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

CHUNK_SIZE = 1024  # samples — matches real PortAudio callback size


class SegmentResult(TypedDict):
    offset_s: float
    duration_s: float
    text: str
    words: int


class BaselineFile(TypedDict):
    source: str
    wav_file: str
    silence_threshold: float
    min_silence_ms: int
    segments: list[SegmentResult]
    total_words: int


def format_duration(seconds: float) -> str:
    """Format seconds as M:SS or H:MM:SS."""
    s = int(seconds)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def format_offset(seconds: float) -> str:
    """Format a timestamp offset as M:SS."""
    s = int(seconds)
    m, s = divmod(s, 60)
    return f"{m}:{s:02d}"
