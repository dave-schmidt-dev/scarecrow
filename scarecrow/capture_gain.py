"""Owner of capture gain sidecar persistence, accumulation, and application.

Scarecrow preserves raw microphone PCM in archive WAV files before
``MIC_GAIN * MIC_CALL_MODE_GAIN``. Live STT receives the boosted audio, while
archive-reading consumers (gap-fill re-transcription and mic diarization)
require gain correction to match what live STT heard.

This module provides:
- ``WriterQueueItem``: carried item preserving callback-captured effective gain.
- ``CaptureGainAccumulator``: coalesces gain spans only for writer-confirmed frames.
- Sidecar schema ``scarecrow.capture_gain.v1`` (``capture_gain.json``) bound to
  exact archive registry asset identity and extents.
- Fail-closed reader: missing/legacy metadata stays unknown (never inferred);
  invalid or mismatched metadata refuses boosting.
- Pure gain application: applies gain exactly once before resampling in
  gap-fill cuts and mic diarization temporary preparation.
- Sys audio and AEC support are never boosted.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from scarecrow.session.archive_spans import (
    MAX_ASSETS,
    MAX_REGISTRY_BYTES,
    ArchiveSpanError,
    _read_json,
    atomic_json,
    canonical_asset_id,
)
from scarecrow.session_layout import CAPTURE_GAIN, SUPPORT_AUDIO_PREFIX
from scarecrow.source_sample_clock import canonical_digest

log = logging.getLogger(__name__)

CAPTURE_GAIN_NAME = CAPTURE_GAIN.name
CAPTURE_GAIN_SCHEMA = "scarecrow.capture_gain.v1"
MAX_GAIN_BYTES = MAX_REGISTRY_BYTES
MAX_GAIN_SPANS = 4096

_ENTRY_KEYS = frozenset(
    {
        "audio_asset_id",
        "source",
        "segment_id",
        "sample_rate",
        "written_frames",
        "spans",
        "asset_digest",
    }
)


class WriterQueueItem(tuple):
    """Queued tuple carrying audio buffer, optional clock ticket, and captured gain."""

    gain: float | None

    def __new__(
        cls,
        tag: str,
        data: np.ndarray,
        ticket: Any | None = None,
        gain: float | None = None,
    ) -> WriterQueueItem:
        if ticket is not None:
            inst = super().__new__(cls, (tag, data, ticket))
        else:
            inst = super().__new__(cls, (tag, data))
        inst.gain = (
            float(gain)
            if type(gain) in (int, float) and math.isfinite(gain) and gain >= 0
            else None
        )
        return inst


class CaptureGainAccumulator:
    """Accumulates coalesced gain spans only for writer-confirmed frames."""

    def __init__(self) -> None:
        self._spans: list[dict[str, Any]] = []
        self._overflow = False
        self._invalid = False

    @property
    def overflow(self) -> bool:
        return self._overflow

    @property
    def spans(self) -> list[dict[str, Any]]:
        return [dict(s) for s in self._spans]

    def record_frames(self, start: int, frames: int, gain: float | None) -> None:
        """Record acknowledged archive frames with their callback-captured gain."""
        if frames <= 0:
            return
        if type(gain) not in (int, float) or not math.isfinite(gain) or gain < 0:
            self._invalid = True
            return
        if self._overflow or self._invalid:
            return
        end = start + frames
        gain_val = float(gain)
        if self._spans:
            last = self._spans[-1]
            if last["end_frame"] == start and last["gain"] == gain_val:
                last["end_frame"] = end
                return
        if len(self._spans) >= MAX_GAIN_SPANS:
            self._overflow = True
            return
        self._spans.append({"start_frame": start, "end_frame": end, "gain": gain_val})

    def snapshot(self, asset: dict[str, Any]) -> dict[str, Any]:
        """Produce validated asset metadata bound to the registry asset."""
        if self._overflow:
            raise ArchiveSpanError("capture gain capacity exceeded")
        if self._invalid:
            raise ArchiveSpanError("invalid non-finite gain captured")
        stem = canonical_asset_id(asset["audio_asset_id"])
        source = asset["source"]
        if source != "mic":
            raise ArchiveSpanError("capture gain only valid for mic assets")
        written_frames = int(asset["written_frames"])
        if written_frames < 0:
            raise ArchiveSpanError("negative written frames")
        if self._spans and self._spans[-1]["end_frame"] > written_frames:
            raise ArchiveSpanError("gain spans exceed written frames")
        return {
            "audio_asset_id": stem,
            "source": source,
            "segment_id": str(asset["segment_id"]),
            "sample_rate": int(asset["sample_rate"]),
            "written_frames": written_frames,
            "spans": [dict(s) for s in self._spans],
            "asset_digest": canonical_digest(asset),
        }


def publish_capture_gain(
    session_dir: Path | str,
    recording_id: str,
    entries: Iterable[dict[str, Any]],
) -> None:
    """Atomically commit the capture gain sidecar for all finished assets."""
    atomic_json(
        CAPTURE_GAIN.at(Path(session_dir)),
        {
            "schema": CAPTURE_GAIN_SCHEMA,
            "recording_id": recording_id,
            "assets": list(entries),
        },
    )


def _validate_gain_entry(entry: dict[str, Any], asset: dict[str, Any]) -> None:
    """Validate one asset entry against its registry counterpart."""
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise ArchiveSpanError("invalid capture gain entry schema")
    stem = canonical_asset_id(entry["audio_asset_id"])
    if stem != asset["audio_asset_id"]:
        raise ArchiveSpanError("gain asset id mismatch")
    if entry["source"] != "mic" or asset["source"] != "mic":
        raise ArchiveSpanError("gain asset source mismatch or non-mic")
    if (
        type(entry["segment_id"]) is not str
        or entry["segment_id"] != asset["segment_id"]
    ):
        raise ArchiveSpanError("gain asset segment mismatch")
    if (
        type(entry["sample_rate"]) is not int
        or entry["sample_rate"] != asset["sample_rate"]
    ):
        raise ArchiveSpanError("gain asset sample rate mismatch")
    if (
        type(entry["written_frames"]) is not int
        or entry["written_frames"] != asset["written_frames"]
    ):
        raise ArchiveSpanError("gain asset written frames mismatch")
    if entry["asset_digest"] != canonical_digest(asset):
        raise ArchiveSpanError("capture gain asset binding mismatch")
    spans = entry["spans"]
    if not isinstance(spans, list) or len(spans) > MAX_GAIN_SPANS:
        raise ArchiveSpanError("invalid gain spans structure or capacity")
    prev_end = 0
    written = int(entry["written_frames"])
    for span in spans:
        if not isinstance(span, dict) or set(span) != {
            "start_frame",
            "end_frame",
            "gain",
        }:
            raise ArchiveSpanError("invalid span schema")
        s, e = span["start_frame"], span["end_frame"]
        g = span["gain"]
        if type(s) is not int or type(e) is not int or not (0 <= s < e <= written):
            raise ArchiveSpanError("invalid span frame range")
        if s < prev_end:
            raise ArchiveSpanError("unordered or overlapping gain spans")
        if type(g) not in (int, float) or not math.isfinite(g) or g < 0:
            raise ArchiveSpanError("invalid span gain value")
        prev_end = e


def load_capture_gain(
    session_dir: Path | str,
    registry: dict[str, Any] | None,
) -> dict[str, dict[str, Any]] | None:
    """Load validated capture gain sidecar, or None if absent/legacy.

    Raises ArchiveSpanError on malformed, forged, or mismatched metadata.
    """
    path = CAPTURE_GAIN.at(Path(session_dir))
    if not path.exists() and not path.is_symlink():
        return None
    if not path.is_file():
        raise ArchiveSpanError("capture gain sidecar is not a regular file")
    if registry is None:
        raise ArchiveSpanError("registry required to validate capture gain")
    value = _read_json(path, MAX_GAIN_BYTES)
    if (
        not isinstance(value, dict)
        or set(value) != {"schema", "recording_id", "assets"}
        or value["schema"] != CAPTURE_GAIN_SCHEMA
        or value["recording_id"] != registry.get("recording_id")
        or not isinstance(value["assets"], list)
        or len(value["assets"]) > MAX_ASSETS
    ):
        raise ArchiveSpanError("capture gain schema/recording mismatch")
    assets = {
        a["audio_asset_id"]: a
        for a in registry["assets"]
        if a.get("asset_role") is None and a.get("source") == "mic"
    }
    result: dict[str, dict[str, Any]] = {}
    for entry in value["assets"]:
        if not isinstance(entry, dict):
            raise ArchiveSpanError("invalid capture gain entry schema")
        stem = canonical_asset_id(entry.get("audio_asset_id", ""))
        if stem not in assets or stem in result:
            raise ArchiveSpanError("unregistered or duplicate gain asset")
        _validate_gain_entry(entry, assets[stem])
        result[stem] = entry
    return result


def apply_gain_to_samples(
    samples: np.ndarray,
    start_frame: int,
    end_frame: int,
    spans: Sequence[dict[str, Any]] | None,
) -> np.ndarray:
    """Pure gain application across a half-open frame range [start_frame, end_frame).

    Multiplies samples by the applicable span gain and clips once:
    Float input is normalized PCM; integer input is signed 16-bit PCM.
    The input array is never modified. No amplitude-based format guessing.
    """
    if spans is None or not spans or end_frame <= start_frame:
        return samples
    count = end_frame - start_frame
    if len(samples) != count:
        raise ValueError(f"samples length {len(samples)} != frame count {count}")

    relevant = [
        s
        for s in spans
        if s["end_frame"] > start_frame and s["start_frame"] < end_frame
    ]
    if not relevant or all(s["gain"] == 1.0 for s in relevant):
        return samples

    out = samples.copy()
    is_float = np.issubdtype(samples.dtype, np.floating)

    for span in relevant:
        sub_start = max(start_frame, span["start_frame"])
        sub_end = min(end_frame, span["end_frame"])
        if sub_start >= sub_end:
            continue
        rel_s = sub_start - start_frame
        rel_e = sub_end - start_frame
        gain = float(span["gain"])
        if gain == 1.0:
            continue

        chunk = out[rel_s:rel_e]
        if is_float:
            boosted = chunk * gain
            out[rel_s:rel_e] = np.clip(boosted, -1.0, 32767.0 / 32768.0)
        else:
            boosted = np.clip(chunk.astype(np.float64) * gain, -32768, 32767)
            out[rel_s:rel_e] = boosted.astype(samples.dtype)

    return out


def apply_capture_gain_to_range(
    samples: np.ndarray,
    range_item: dict[str, Any],
    *,
    capture_gain_entries: dict[str, dict[str, Any]] | None = None,
) -> np.ndarray:
    """Apply authorized gain to a located raw mic range; otherwise pass through."""
    if range_item.get("source") != "mic":
        return samples
    stem = canonical_asset_id(range_item.get("audio_asset_id", ""))
    if stem.startswith(SUPPORT_AUDIO_PREFIX):
        return samples
    if not capture_gain_entries or stem not in capture_gain_entries:
        return samples
    entry = capture_gain_entries[stem]
    start = range_item["start_frame"]
    end = range_item["end_frame"]
    return apply_gain_to_samples(samples, start, end, entry.get("spans"))


__all__ = [
    "CAPTURE_GAIN_NAME",
    "CAPTURE_GAIN_SCHEMA",
    "MAX_GAIN_BYTES",
    "MAX_GAIN_SPANS",
    "CaptureGainAccumulator",
    "WriterQueueItem",
    "apply_capture_gain_to_range",
    "apply_gain_to_samples",
    "load_capture_gain",
    "publish_capture_gain",
]
