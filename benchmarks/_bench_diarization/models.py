"""
Audio file, segment, per-speaker stats, and diarization/transcript result dataclasses.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class AudioFile:
    path: Path
    channel: str  # "mic" or "sys"
    segment: int  # 1-based
    duration_s: float
    sample_rate: int
    channels: int


@dataclass
class SpeakerSegment:
    start: float
    end: float
    speaker: str

    @property
    def duration(self) -> float:
        return self.end - self.start


@dataclass
class SpeakerStats:
    speaker: str
    speech_time_s: float
    segment_count: int
    avg_duration_s: float
    min_duration_s: float
    max_duration_s: float


@dataclass
class DiarResult:
    audio_file: AudioFile
    segments: list[SpeakerSegment]
    speaker_count: int
    speaker_stats: list[SpeakerStats]
    total_speech_s: float
    coverage_pct: float  # % of audio with a speaker assigned
    wall_time_s: float
    rss_peak_mb: float
    flags: list[str]


@dataclass
class TranscriptEntry:
    elapsed: int
    text: str
    source: str | None  # None for pre-dual-channel sessions
