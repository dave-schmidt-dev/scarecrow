"""Read-only, source-bound playback ranges for speaker confirmation quotes."""

from __future__ import annotations

import json
import logging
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
    """Resolve each selected quote once, preserving unavailable positions."""

    def __init__(self, session: Path):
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
        """Return exact turn ranges, or a labeled diarized excerpt for legacy audio."""
        result = []
        for row in info.get("sample_events", []):
            try:
                result.append(self._sample(row, info["channel"], segment))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                log.warning("Speaker quote audio is unavailable", exc_info=False)
                result.append(None)
        return result

    def _sample(self, row: dict, source: str, segment: int) -> dict | None:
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
            ranges = []
            for item in turn["ranges"]:
                from scarecrow.session.archive_spans import resolve_archive_asset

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
        import math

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
