"""Read a stopped recording's turn-to-audio map (the replay and re-STT input).

A recording already persists everything needed to cut a transcript turn's
audio back out of the archive: ``archive_spans.json`` (per asset format and
extent) plus ``archive_turn_spans.jsonl`` (one writer-acknowledged span map per
persisted transcript line, bound to that line's raw bytes by digest). This
module joins them with ``transcript.jsonl`` and ``stt_gaps.json`` into one
read model in a single coordinate system, so a consumer never touches elapsed
seconds:

    ``(source, segment_id, audio_asset_id, [start_frame, end_frame), sample_rate)``

Only audio that a writer acknowledged is located. A span whose position the
archive never confirmed stays an explicit ``unlocated`` extent with its reason
and a loss class:

- ``archive_write_gap``: the frames never reached the WAV (queue overflow,
  failed write, discontinuity). Nothing exists to cut; the file is shorter
  than the clock by exactly this.
- ``unmapped``: audio the archive may hold but no acknowledgement placed
  (for example an AEC extent without its writer ticket). When the AEC source
  has a complete typed support asset, mic turns map to the exact pre-APM,
  resampled near input, never to cleaned output or guessed raw-mic offsets.

A recording without the registry or journal (older, imported or interrupted)
yields an ``available == False`` map with the reason; every pre-existing reader
is unchanged. ``transcript.jsonl`` is only read, so every digest that binds its
bytes stays valid. Schema and examples: ``docs/turn-audio-map.md``.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from scarecrow.batch_jobs.dropped_intervals import SIDECAR_SCHEMAS
from scarecrow.recording_document import (
    RecordingDocumentError,
    compute_digest,
    compute_entry_digest,
)
from scarecrow.session.archive_spans import (
    ArchiveSpanError,
    canonical_asset_id,
    load_archive_spans,
    resolve_archive_asset,
)
from scarecrow.session.archive_turn_spans import iter_archive_turn_spans
from scarecrow.session_layout import ARCHIVE_TURN_SPANS_INCOMPLETE, STT_GAPS
from scarecrow.source_audio_ranges import is_located, split_envelopes
from scarecrow.source_sample_clock import ClockEnvelope

log = logging.getLogger(__name__)

SCHEMA = "scarecrow.turn_audio_map.v1"
CAPTURE_SOURCES = ("mic", "sys")
MAX_TRANSCRIPT_BYTES = 256 * 1024 * 1024
MAX_GAPS_BYTES = 1024 * 1024


@dataclass
class TurnAudioMap:
    """Located audio of every capture turn and dropped interval of a recording."""

    session_dir: Path
    recording_id: str
    available: bool
    reason: str | None
    segments: list[dict] = field(default_factory=list)
    segment_boundaries: list[dict] = field(default_factory=list)
    turns: list[dict] = field(default_factory=list)
    gaps: list[dict] = field(default_factory=list)
    clock_seconds: float | None = None
    journal_complete: bool = True
    _registry: dict | None = field(default=None, repr=False)
    _paths: dict[str, Path] = field(default_factory=dict, repr=False)
    _source_digests: dict[str, str] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        """Counts and coordinates only; no transcript text and no session path."""
        return {
            "schema": SCHEMA,
            "recording_id": self.recording_id,
            "available": self.available,
            "reason": self.reason,
            "clock_seconds": self.clock_seconds,
            "journal_complete": self.journal_complete,
            "segments": self.segments,
            "segment_boundaries": self.segment_boundaries,
            "turns": self.turns,
            "gaps": self.gaps,
        }

    def turn(self, turn_id: str) -> dict | None:
        """The turn entry for ``line-<n>``, if the transcript has that line."""
        return next((t for t in self.turns if t["turn_id"] == turn_id), None)

    def source_digest_for_turn(self, turn_id: str) -> str | None:
        """Return the raw transcript-entry digest without changing map output."""
        return self._source_digests.get(turn_id)

    def read_range(self, item: dict, *, dtype: str = "int16") -> np.ndarray:
        """Return the exact frames of one located range as ``(frames, channels)``.

        Raises:
            ArchiveSpanError: the asset is not one this map resolved, or the
                range lies outside its registered extent.
        """
        stem = canonical_asset_id(item["audio_asset_id"])
        asset = next((s for s in self.segments if s["audio_asset_id"] == stem), None)
        if asset is None or self._registry is None:
            raise ArchiveSpanError("unresolved audio asset")
        path = self._paths.get(stem)
        if path is None:
            path = resolve_archive_asset(self.session_dir, self._registry, stem)
            self._paths[stem] = path
        start, end = item["start_frame"], item["end_frame"]
        if not 0 <= start < end <= asset["frames"]:
            raise ArchiveSpanError("range outside registered extent")
        import soundfile as sf

        with sf.SoundFile(str(path)) as handle:
            handle.seek(start)
            data = handle.read(end - start, dtype=dtype, always_2d=True)
        if len(data) != end - start:
            raise ArchiveSpanError("short audio read")
        return data

    def read_turn(self, turn_id: str, *, dtype: str = "int16") -> list[np.ndarray]:
        """Located audio of one turn, one array per range, in turn order."""
        turn = self.turn(turn_id)
        if turn is None:
            raise KeyError(turn_id)
        return [self.read_range(item, dtype=dtype) for item in turn["ranges"]]

    def summary(self) -> dict:
        """Counts-only coverage figures (no names, text or paths)."""
        counts: dict[str, dict] = {}
        for source in CAPTURE_SOURCES:
            mine = [t for t in self.turns if t["source"] == source]
            counts[source] = {
                "turns": len(mine),
                **{
                    status: sum(1 for t in mine if t["status"] == status)
                    for status in ("exact", "partial", "unlocated")
                },
                "archive_seconds": round(
                    sum(
                        s["duration_s"]
                        for s in self.segments
                        if s["source"] == source and s.get("asset_role") is None
                    ),
                    3,
                ),
                "support_seconds": round(
                    sum(
                        s["duration_s"]
                        for s in self.segments
                        if s["source"] == source
                        and s.get("asset_role") == "aec_near_support"
                    ),
                    3,
                ),
            }
        return {
            "available": self.available,
            "reason": self.reason,
            "clock_seconds": self.clock_seconds,
            "sources": counts,
            "gaps": {
                "intervals": len(self.gaps),
                "located": sum(1 for g in self.gaps if g["located"]),
            },
        }


def _unavailable(session: Path, recording_id: str, reason: str) -> TurnAudioMap:
    return TurnAudioMap(session, recording_id, False, reason)


def _scan_transcript(raw: bytes):
    """Capture turns, rotation boundaries and the last elapsed clock reading."""
    turns, boundaries, clock = [], [], None
    for index, line in enumerate(raw.splitlines(keepends=True)):
        if not line.strip():
            continue
        event = json.loads(line)
        if not isinstance(event, dict):
            continue
        elapsed = event.get("elapsed")
        if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
            clock = max(clock or 0.0, float(elapsed))
        if event.get("type") == "segment_boundary":
            boundaries.append(
                {"segment": event.get("segment"), "elapsed": event.get("elapsed")}
            )
        elif event.get("type") == "transcript" and event.get("source") in (
            CAPTURE_SOURCES
        ):
            turns.append(
                {
                    "index": index,
                    "source": event["source"],
                    "elapsed": elapsed,
                    "digest": compute_digest(line),
                    "entry_digest": compute_entry_digest(event),
                }
            )
    return turns, boundaries, clock


def _segment_table(registry: dict) -> list[dict]:
    table = []
    for asset in registry["assets"]:
        rate = asset["sample_rate"]
        row = {
            "source": asset["source"],
            "segment_id": asset["segment_id"],
            "audio_asset_id": asset["audio_asset_id"],
            "sample_rate": rate,
            "channels": len(asset["channel_layout"]),
            "frames": asset["written_frames"],
            "duration_s": round(asset["written_frames"] / rate, 3),
        }
        if asset.get("asset_role") is not None:
            row["asset_role"] = asset["asset_role"]
        table.append(row)
    table.sort(key=lambda s: (s["source"], int(s["segment_id"])))
    return table


def _validated(item: dict, source: str, registry_assets: dict) -> str | None:
    """Reason a located range cannot be trusted against the registry, else None."""
    asset = registry_assets.get(item["audio_asset_id"])
    if asset is None or item["source"] != source or asset["source"] != source:
        return "archive_context_mismatch"
    if (
        asset.get("asset_role") == "aec_near_support"
        and asset["terminal_status"] != "complete"
    ):
        return "archive_asset_unavailable"
    if not 0 <= item["start_frame"] < item["end_frame"] <= asset["written_frames"]:
        return "archive_extent_unavailable"
    if item["sample_rate"] != asset["sample_rate"]:
        return "archive_context_mismatch"
    return None


def _member_or_unlocated(envelope: ClockEnvelope, members: dict) -> ClockEnvelope:
    """Downgrade a located span whose exact context the registry never recorded."""
    if not is_located(envelope):
        return envelope
    wire = envelope.context.wire_identity()
    try:
        wire["audio_asset_id"] = canonical_asset_id(wire["audio_asset_id"])
    except ArchiveSpanError:
        return envelope.unavailable_mapping("archive_context_mismatch")
    asset = members.get(wire["audio_asset_id"])
    if asset is None or wire not in asset["contexts"]:
        return envelope.unavailable_mapping("archive_context_mismatch")
    if (
        asset.get("asset_role") == "aec_near_support"
        and asset["terminal_status"] != "complete"
    ):
        return envelope.unavailable_mapping("archive_asset_unavailable")
    return envelope


def _classify_turn(row: dict, ref: dict, registry: dict) -> dict:
    """Join one journal row with its transcript line into a turn entry."""
    envelopes = [
        ClockEnvelope.from_dict(raw, resource_incarnation="turn-audio-map")
        for raw in row["span_map"]["spans"]
    ]
    members = {a["audio_asset_id"]: a for a in registry["assets"]}
    envelopes = [_member_or_unlocated(env, members) for env in envelopes]
    ranges, unlocated = split_envelopes(envelopes)
    kept = []
    for item in ranges:
        item["audio_asset_id"] = canonical_asset_id(item["audio_asset_id"])
        bad = _validated(item, ref["source"], members)
        if bad is None:
            role = members[item["audio_asset_id"]].get("asset_role")
            if role is not None:
                item["asset_role"] = role
            kept.append(item)
        else:
            unlocated.append(
                {
                    "frames": item["end_frame"] - item["start_frame"],
                    "sample_rate": item["sample_rate"],
                    "reason": bad,
                    "evidence_kind": "archive_write_ack",
                    "loss": "unmapped",
                }
            )
    status = "unlocated" if not kept else "partial" if unlocated else "exact"
    return {
        "status": status,
        "ranges": kept,
        "unlocated": unlocated,
        "reason": None if status == "exact" else _first_reason(unlocated),
    }


def _first_reason(unlocated: list[dict]) -> str | None:
    return unlocated[0]["reason"] if unlocated else None


def _load_gaps(session: Path, registry: dict) -> list[dict]:
    """Dropped-interval sidecar entries placed on the registry's assets."""
    path = STT_GAPS.at(session)
    if not path.exists() or path.is_symlink():
        return []
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_GAPS_BYTES + 1)
        value = json.loads(data) if len(data) <= MAX_GAPS_BYTES else None
    except (OSError, ValueError):
        return []
    if not isinstance(value, dict) or value.get("schema") not in SIDECAR_SCHEMAS:
        return []
    members = {a["audio_asset_id"]: a for a in registry["assets"]}
    gaps = []
    for interval in value.get("intervals", []):
        # v1 intervals carry no archive ranges: kept, explicitly unlocated.
        located, rejected = [], 0
        for item in interval.get("ranges", []):
            try:
                item = {
                    **item,
                    "audio_asset_id": canonical_asset_id(item["audio_asset_id"]),
                }
                bad = _validated(item, interval.get("source"), members)
            except (ArchiveSpanError, KeyError, TypeError):
                bad = "malformed"
            if bad is None:
                located.append(item)
            else:
                rejected += 1
        gaps.append(
            {
                "source": interval.get("source"),
                "bucket": interval.get("bucket"),
                "start_s": interval.get("start_s"),
                "duration_s": interval.get("duration_s"),
                "bounds": interval.get("bounds", "none") if located else "none",
                "located": bool(located) and not rejected,
                "ranges": located,
                "unlocated": interval.get("unlocated", []),
                "unlocated_truncated": interval.get("unlocated_truncated", 0),
                "ranges_rejected": rejected,
                "ranges_truncated": interval.get("ranges_truncated", 0),
            }
        )
    return gaps


def transcript_turn_pairs(session_dir: Path | str) -> list[tuple[str, str]]:
    """``(entry_id, source)`` of every capture turn, from the transcript alone.

    Uses the same line numbering as the map's turns, so it also serves
    recordings whose archive cannot be located (older or imported ones).
    Returns an empty list when the transcript is missing, a symlink, too large
    or unreadable; never raises.
    """
    transcript = Path(session_dir) / "transcript.jsonl"
    try:
        if transcript.is_symlink() or not transcript.is_file():
            return []
        if transcript.stat().st_size > MAX_TRANSCRIPT_BYTES:
            return []
        turns, _boundaries, _clock = _scan_transcript(transcript.read_bytes())
    except (OSError, ValueError, TypeError):
        return []
    return [(f"line_{ref['index']}", ref["source"]) for ref in turns]


def build_turn_audio_map(session_dir: Path | str, recording_id: str | None = None):
    """Build the map for one stopped recording; never raises on bad archives.

    Args:
        session_dir: The recording directory (read only; nothing is written).
        recording_id: Archive recording id; defaults to the durable address
            resolution of the directory name, as post-stop reconciliation does.

    Returns:
        A ``TurnAudioMap``. ``available`` is False with a ``reason`` when the
        registry, journal or transcript cannot be proven, in which case no
        position is offered.
    """
    from scarecrow.poststop_speaker_reconciliation import archive_recording_id

    session = Path(session_dir)
    rid = recording_id or session.name
    try:
        rid = archive_recording_id(session, rid)
        if session.is_symlink():
            return _unavailable(session, rid, "symlink_recording_directory")
        transcript = session / "transcript.jsonl"
        if transcript.is_symlink() or not transcript.is_file():
            return _unavailable(session, rid, "transcript_unavailable")
        if transcript.stat().st_size > MAX_TRANSCRIPT_BYTES:
            return _unavailable(session, rid, "transcript_too_large")
        raw = transcript.read_bytes()
        lines, boundaries, clock = _scan_transcript(raw)
        registry = load_archive_spans(session, rid)
        rows = {
            row["turn_id"]: row
            for row in iter_archive_turn_spans(session, rid, allow_incomplete=True)
        }
    except (
        ArchiveSpanError,
        RecordingDocumentError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
    ) as exc:
        reason = (
            "archive_spans_unavailable"
            if isinstance(exc, ArchiveSpanError)
            else ("transcript_unreadable")
        )
        log.debug("turn audio map unavailable: %r", exc)
        return _unavailable(session, rid, reason)
    result = TurnAudioMap(
        session,
        rid,
        True,
        None,
        segments=_segment_table(registry),
        segment_boundaries=boundaries,
        clock_seconds=clock,
        journal_complete=not ARCHIVE_TURN_SPANS_INCOMPLETE.at(session).exists(),
    )
    result._registry = registry
    result._source_digests = {
        f"line-{ref['index']}": ref["entry_digest"] for ref in lines
    }
    unknown = set(rows) - {f"line-{ref['index']}" for ref in lines}
    if unknown:
        return _unavailable(session, rid, "foreign_journal_turn")
    for ref in lines:
        turn_id = f"line-{ref['index']}"
        entry = {
            "turn_id": turn_id,
            "entry_id": f"line_{ref['index']}",
            "source": ref["source"],
            "elapsed": ref["elapsed"],
        }
        row = rows.get(turn_id)
        if row is None:
            entry.update(
                status="unlocated",
                ranges=[],
                unlocated=[],
                reason="missing_durable_turn_map",
            )
        elif row["source_digest"] != ref["digest"]:
            entry.update(
                status="unlocated",
                ranges=[],
                unlocated=[],
                reason="journal_source_anchor_mismatch",
            )
        else:
            try:
                entry.update(_classify_turn(row, ref, registry))
            except (ValueError, TypeError, KeyError):
                entry.update(
                    status="unlocated",
                    ranges=[],
                    unlocated=[],
                    reason="invalid_turn_map",
                )
        result.turns.append(entry)
    result.gaps = _load_gaps(session, registry)
    return result
