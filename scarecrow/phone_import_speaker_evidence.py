"""Bind verified phone transcript intervals to the Mac's local diarization."""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import uuid
from dataclasses import replace
from decimal import Decimal, InvalidOperation
from itertools import pairwise
from pathlib import Path

from .recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    RecordingDocumentError,
)
from .recording_document_projection import scope_key
from .session.phone_import_processing import validate_phone_admission
from .session.wav_extent import header_covers_file
from .session_layout import diarization_path

_SAMPLE_RATE = 16_000
_SAMPLE_FRAMES_PER_MS = _SAMPLE_RATE // 1_000
_MAX_EVENT_BYTES = 64 * 1024**2


def _identity(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _phone_events(session_dir: Path, frame_count: int):
    """Return capture boundaries and uncovered ranges, failing closed if untimed."""
    from .recording_document import _read_file_safe

    raw = _read_file_safe(session_dir / "iphone_events.jsonl", _MAX_EVENT_BYTES)
    try:
        rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]
    except (UnicodeDecodeError, ValueError) as exc:
        raise DocumentConflictError("phone event source is invalid") from exc
    if not all(isinstance(row, dict) for row in rows):
        raise DocumentConflictError("phone event source is invalid")

    boundaries: list[int] = []
    gaps: list[tuple[int, int]] = []
    for row in rows:
        if row.get("kind", row.get("type")) != "lifecycle":
            continue
        event = row.get("lifecycle_event")
        metadata = row.get("metadata")
        if event == "capture_transition":
            if (
                not isinstance(metadata, dict)
                or metadata.get("sample_rate") != str(_SAMPLE_RATE)
                or not isinstance(metadata.get("sample_frame"), str)
                or not metadata["sample_frame"].isdigit()
            ):
                raise DocumentConflictError("phone capture boundary is untimed")
            boundary = int(metadata["sample_frame"])
            if not 0 < boundary < frame_count:
                raise DocumentConflictError("phone capture boundary is invalid")
            boundaries.append(boundary)
        elif event == "transcript_coverage_gap":
            if (
                not isinstance(metadata, dict)
                or metadata.get("wav_frame_timeline_version") != "1"
            ):
                raise DocumentConflictError("phone transcript gap is untimed")
            start, end = metadata.get("range_start_ms"), metadata.get("range_end_ms")
            if (
                not isinstance(start, str)
                or not start.isdigit()
                or not isinstance(end, str)
                or not end.isdigit()
            ):
                raise DocumentConflictError("phone transcript gap is invalid")
            start_frame, end_frame = (
                int(start) * _SAMPLE_FRAMES_PER_MS,
                int(end) * _SAMPLE_FRAMES_PER_MS,
            )
            if start_frame >= end_frame or start_frame > frame_count:
                raise DocumentConflictError("phone transcript gap is invalid")
            gaps.append((start_frame, min(frame_count, end_frame)))
    return boundaries, gaps


def _verified_wav(session_dir: Path, receipt: dict) -> int:
    """Inspect the receipt-bound WAV without accepting links or stale headers."""
    import soundfile as sf

    path = session_dir / "audio.wav"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise DocumentConflictError("phone audio is not a regular file")
        before_identity = _identity(before)
        if before.st_size != receipt.get("audio_byte_count"):
            raise DocumentConflictError("phone audio size changed")
        info = sf.info(path)
        if (
            info.format != "WAV"
            or info.subtype != "PCM_16"
            or info.channels != 1
            or info.samplerate != _SAMPLE_RATE
            or type(info.frames) is not int
            or info.frames <= 0
            or not header_covers_file(path, info, before.st_size)
            or _identity(os.fstat(fd)) != before_identity
            or _identity(path.stat(follow_symlinks=False)) != before_identity
        ):
            raise DocumentConflictError("phone WAV frame timeline is invalid")
        return info.frames
    finally:
        os.close(fd)


def _frame(value: object) -> int:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise DocumentConflictError("phone diarization frame boundary is invalid")
    try:
        frames = Decimal(str(value)) * _SAMPLE_RATE
    except InvalidOperation as exc:
        raise DocumentConflictError(
            "phone diarization frame boundary is invalid"
        ) from exc
    integral = frames.to_integral_value()
    if frames != integral or integral < 0:
        raise DocumentConflictError("phone diarization frame boundary is invalid")
    return int(integral)


def _sidecar(session_dir: Path, receipt: dict, receipt_sha256: str, frame_count: int):
    """Load one automatic diarization run bound to this exact phone WAV."""
    from .recording_document import RecordingDocumentError, _read_file_safe

    try:
        value = json.loads(_read_file_safe(diarization_path(session_dir, "mic", 1)))
    except (FileNotFoundError, OSError, ValueError, RecordingDocumentError):
        return None
    if (
        not isinstance(value, dict)
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("channel") != "mic"
        or type(value.get("segment")) is not int
        or value["segment"] != 1
        or value.get("audio_sha256") != receipt.get("audio_sha256")
        or not isinstance(value.get("run_id"), str)
        or not isinstance(value.get("segments"), list)
        or not isinstance(value.get("speaker_names"), list)
    ):
        return None
    try:
        parsed_run = uuid.UUID(value["run_id"])
    except (ValueError, AttributeError):
        return None
    if str(parsed_run) != value["run_id"]:
        return None

    timeline = value.get("phone_wav_timeline")
    if (
        not isinstance(timeline, dict)
        or timeline.get("version") != 1
        or timeline.get("session_id") != receipt.get("session_id")
        or timeline.get("manifest_digest") != receipt.get("manifest_digest")
        or timeline.get("receipt_sha256") != receipt_sha256
        or timeline.get("audio_sha256") != receipt.get("audio_sha256")
        or timeline.get("sample_rate") != _SAMPLE_RATE
        or timeline.get("frame_count") != frame_count
    ):
        return None

    spans = []
    for row in value["segments"]:
        if not isinstance(row, dict):
            return None
        label = row.get("speaker")
        if (
            not isinstance(label, str)
            or not label
            or len(label) > 128
            or any(ord(character) < 0x20 for character in label)
        ):
            return None
        try:
            start, end = _frame(row.get("start")), _frame(row.get("end"))
        except DocumentConflictError:
            return None
        if not 0 <= start < end <= frame_count:
            return None
        spans.append((start, end, label))
    return value, spans


def _covered_cluster(start: int, end: int, spans: list[tuple[int, int, str]]):
    """Return one label only for continuous, unambiguous whole-range coverage."""
    boundaries = {start, end}
    for left, right, _label in spans:
        if left < end and right > start:
            boundaries.update((max(start, left), min(end, right)))
    labels: set[str] = set()
    ordered = sorted(boundaries)
    for left, right in pairwise(ordered):
        covering = {
            label
            for span_start, span_end, label in spans
            if span_start <= left and span_end >= right
        }
        if len(covering) != 1:
            return None
        labels.update(covering)
        if len(labels) != 1:
            return None
    return next(iter(labels)) if labels else None


def project_phone_import_speaker_evidence(
    session_dir: Path,
    entries: list,
    *,
    verification_cache=None,
    admission_evidence: dict | None = None,
    phone_index_snapshot=None,
):
    """Return safely bound entries and display evidence for a phone import.

    Any absent or inconsistent proof leaves transcript text untouched and its
    speaker membership unproven. No automatic sidecar name is a human name.
    """
    from .phone_import_source import phone_transcript_event_sources
    from .recording_document import _read_file_safe

    normalized_entries = [
        replace(
            entry,
            run_id=None,
            segment_id="1",
            cluster_label=None,
            membership_proven=False,
            is_audio_import=False,
        )
        if entry.entry_type == "transcript"
        else entry
        for entry in entries
    ]
    try:
        admitted = admission_evidence or validate_phone_admission(
            session_dir.parent,
            directory_name=session_dir.name,
            verification_cache=verification_cache,
            phone_index_snapshot=phone_index_snapshot,
        )
        if (
            admitted.get("directory") != session_dir
            or admitted.get("directory_name") != session_dir.name
        ):
            raise DocumentConflictError("phone import admission address changed")
        receipt = admitted["receipt"]
        transcript = _read_file_safe(session_dir / "transcript.jsonl")
        from types import SimpleNamespace

        sources = phone_transcript_event_sources(
            session_dir,
            SimpleNamespace(source_sha256=hashlib.sha256(transcript).hexdigest()),
        )
        frame_count = _verified_wav(session_dir, receipt)
        boundaries, gaps = _phone_events(session_dir, frame_count)
        sidecar_item = _sidecar(
            session_dir,
            receipt,
            admitted["receipt_sha256"],
            frame_count,
        )
        bound_entries = {
            entry.entry_id: entry
            for entry in normalized_entries
            if entry.entry_type == "transcript"
        }
        entries_by_line = {entry.line_index: entry for entry in normalized_entries}
        memberships: dict[str, str] = {}
        sidecars = {}
        if sidecar_item is not None:
            sidecar, spans = sidecar_item
            sidecars["1"] = sidecar
            for line_index, source in sources.items():
                entry = entries_by_line.get(line_index)
                if entry is None or entry.entry_type != "transcript":
                    continue
                interval = source.range_ms
                if interval is None:
                    continue
                start_ms, end_ms = interval
                start = start_ms * _SAMPLE_FRAMES_PER_MS
                end = end_ms * _SAMPLE_FRAMES_PER_MS
                if (
                    not 0 <= start < end <= frame_count
                    or any(start < point < end for point in boundaries)
                    or any(
                        start < gap_end and gap_start < end
                        for gap_start, gap_end in gaps
                    )
                ):
                    continue
                label = _covered_cluster(start, end, spans)
                if label is None:
                    continue
                updated = replace(
                    entry,
                    run_id=sidecar["run_id"],
                    segment_id="1",
                    cluster_label=label,
                    membership_proven=True,
                )
                bound_entries[entry.entry_id] = updated
                memberships[entry.entry_id] = scope_key(
                    sidecar["run_id"], "1", "mic", label
                )
        else:
            sidecars = {}
        # Keep notes and any non-Mac producer metadata unchanged.
        result_entries = [
            bound_entries.get(entry.entry_id, entry) for entry in normalized_entries
        ]
        reconciliation = {
            "schema": 1,
            "recording_id": session_dir.name,
            "qualified": {},
            "unavailable": {
                entry.entry_id: "phone_line_membership_unavailable"
                for entry in normalized_entries
                if entry.entry_type == "transcript"
                and entry.entry_id not in memberships
            },
            "memberships": memberships,
        }
        return result_entries, {
            "display_segments": {},
            "sidecars": sidecars,
            "segment_map_present": True,
            "poststop_reconciliation": reconciliation,
        }
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        DocumentCapacityError,
        DocumentConflictError,
        RecordingDocumentError,
        RuntimeError,
    ):
        return normalized_entries, {
            "display_segments": {},
            "sidecars": {},
            "segment_map_present": True,
            "poststop_reconciliation": {
                "schema": 1,
                "recording_id": session_dir.name,
                "qualified": {},
                "unavailable": {
                    entry.entry_id: "phone_line_membership_unavailable"
                    for entry in normalized_entries
                    if entry.entry_type == "transcript"
                },
                "memberships": {},
            },
        }
