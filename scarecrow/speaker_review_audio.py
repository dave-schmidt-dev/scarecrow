"""Read-only, source-bound playback ranges for speaker confirmation quotes."""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path

from scarecrow.session_layout import (
    ARCHIVE_SPANS,
    ARCHIVE_TURN_SPANS,
    is_within_recording,
)
from scarecrow.speaker_bootstrap.playback import _audio_path_for_channel
from scarecrow.turn_audio_map import build_turn_audio_map

log = logging.getLogger(__name__)


class SpeakerReviewAudio:
    """Resolve each selected quote once, preserving unavailable positions.

    Attributes:
        session: Path to the recording session directory.
        audio_map: Durable turn-to-audio map for exact quote resolution.
        events: Parsed raw ``transcript.jsonl`` event records.
    """

    def __init__(self, session: Path):
        """Initialize the quote audio resolver for *session*.

        Args:
            session: Recording session directory.
        """
        self.session = session
        self.audio_map = build_turn_audio_map(session)
        self.events = []
        try:
            path = session / "transcript.jsonl"
            if not path.is_symlink() and path.stat().st_size <= 256 * 1024 * 1024:
                self.events = [
                    json.loads(line) if line.strip() else None
                    for line in path.read_bytes().splitlines()
                ]
        except (OSError, ValueError):
            pass

    def samples(self, info: dict, segment: int) -> list[dict | None]:
        """Return exact turn ranges, or a labeled diarized excerpt for legacy audio.

        Args:
            info: Cluster sample dictionary from ``_extract_segment_cluster_samples``.
            segment: 1-based segment number.

        Returns:
            List aligned to ``info.get("sample_events", [])`` containing resolved
            playback metadata dicts or ``None`` for unavailable entries.
        """
        result = []
        for row in info.get("sample_events", []):
            try:
                result.append(self._sample(row, info["channel"], segment))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                log.warning("Speaker quote audio is unavailable", exc_info=False)
                result.append(None)
        return result

    def _sample(self, row: dict, source: str, segment: int) -> dict | None:
        """Resolve one ``sample_events`` entry to quote or legacy excerpt ranges."""
        if self.audio_map.available:
            # Equality includes text, source and timing. Ambiguous repeated events
            # cannot borrow a different turn's audio.
            fields = ("type", "text", "source", "elapsed", "timestamp")
            indices = [
                i
                for i, event in enumerate(self.events)
                if isinstance(event, dict)
                and all(event.get(key) == row["event"].get(key) for key in fields)
            ]
            if len(indices) != 1:
                return None
            turn = self.audio_map.turn(f"line-{indices[0]}")
            if not turn or turn["status"] != "exact" or turn["source"] != source:
                return None
            from scarecrow.session.archive_spans import resolve_archive_asset

            if "word_start_s" in row or "word_end_s" in row:
                word_start = row.get("word_start_s")
                word_end = row.get("word_end_s")
                if (
                    type(word_start) not in (int, float)
                    or type(word_end) not in (int, float)
                    or not math.isfinite(word_start)
                    or not math.isfinite(word_end)
                    or not 0.0 <= word_start < word_end
                ):
                    return None
                if len(turn["ranges"]) == 1:
                    item = turn["ranges"][0]
                    rate = item["sample_rate"]
                    if type(rate) not in (int, float) or rate <= 0:
                        return None
                    duration = (item["end_frame"] - item["start_frame"]) / rate
                    if word_end > duration:
                        return None
                    path = resolve_archive_asset(
                        self.session, self.audio_map._registry, item["audio_asset_id"]
                    )
                    origin = item["start_frame"] / rate
                    return {
                        "kind": "quote",
                        "ranges": [
                            self._range(
                                path,
                                origin + float(word_start),
                                origin + float(word_end),
                            )
                        ],
                    }
                # A word excerpt must not play the whole multi-range turn.
                return None

            ranges = []
            for item in turn["ranges"]:
                path = resolve_archive_asset(
                    self.session, self.audio_map._registry, item["audio_asset_id"]
                )
                rate = item["sample_rate"]
                ranges.append(
                    self._range(
                        path, item["start_frame"] / rate, item["end_frame"] / rate
                    )
                )
            return (
                {"kind": "quote", "ranges": ranges}
                if ranges and len(ranges) <= 64
                else None
            )
        # Older captures have no durable turn map. The diarizer's file-relative
        # interval is valid speaker evidence, but must not be advertised as an
        # exact quote or derived from the transcript's elapsed clock.
        if any(
            path.exists()
            for path in (
                ARCHIVE_SPANS.at(self.session),
                ARCHIVE_TURN_SPANS.at(self.session),
            )
        ):
            return None
        path = _audio_path_for_channel(self.session, source, segment)
        if path is None:
            return None
        start, end = row["start"], row["end"]
        return {
            "kind": "excerpt",
            "ranges": [self._range(path, start, min(end, start + 30))],
        }

    def _range(self, path: Path, start: float, end: float) -> dict:
        """Validate and return audio-file metadata for one playback interval."""
        import soundfile as sf

        if (
            path.is_symlink()
            or not is_within_recording(self.session, path)
            or not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end <= start
        ):
            raise ValueError("Unsafe speaker playback range")
        audio = sf.info(path)
        if end > audio.frames / audio.samplerate + 1 / audio.samplerate:
            raise ValueError("Speaker playback exceeds audio extent")
        stat = path.stat()
        return {
            "file": path.name,
            "start_s": start,
            "end_s": end,
            "duration_s": audio.frames / audio.samplerate,
            "byte_count": stat.st_size,
            "modified_s": stat.st_mtime,
        }
