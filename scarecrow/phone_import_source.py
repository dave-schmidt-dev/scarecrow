"""Verified phone transcript rows mapped to immutable phone events."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.recording_document import (
    MAX_DOCUMENT_BYTES,
    DocumentConflictError,
    _read_file_safe,
)

MAX_PHONE_EVENT_BYTES = 64 * 1024**2
_INTEGER_TEXT = re.compile(r"-?[0-9]{1,20}\Z")


@dataclass(frozen=True, slots=True)
class PhoneTranscriptEventSource:
    """Verified phone event identity with optional versioned source timing."""

    event_id: str
    range_ms: tuple[int, int] | None


def _event_id(value: object) -> str:
    """Validate one event identity without leaking malformed source data."""
    if not isinstance(value, str):
        raise DocumentConflictError("phone event identity is invalid")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise DocumentConflictError("phone event identity is invalid") from exc
    if not 1 <= size <= 128 or any(ord(character) < 0x20 for character in value):
        raise DocumentConflictError("phone event identity is invalid")
    return value


def _timeline_range(metadata: object) -> tuple[int, int] | None:
    """Return only an explicit, versioned, valid WAV-clock interval."""
    if (
        not isinstance(metadata, dict)
        or metadata.get("wav_frame_timeline_version") != "1"
    ):
        return None
    raw_start, raw_end = metadata.get("range_start_ms"), metadata.get("range_end_ms")
    if (
        not isinstance(raw_start, str)
        or not _INTEGER_TEXT.fullmatch(raw_start)
        or not isinstance(raw_end, str)
        or not _INTEGER_TEXT.fullmatch(raw_end)
    ):
        return None
    start, end = int(raw_start), int(raw_end)
    if not 0 <= start < end < (1 << 63):
        return None
    return start, end


def _timestamp_seconds(value: object, *, legacy: bool) -> int:
    if value is None and legacy:
        return 0
    if not isinstance(value, str):
        raise DocumentConflictError("phone event timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DocumentConflictError("phone event timestamp is invalid") from exc
    if parsed.tzinfo is None:
        raise DocumentConflictError("phone event timestamp is invalid")
    return int(parsed.astimezone(UTC).timestamp())


def phone_transcript_event_sources(
    directory: Path, doc
) -> dict[int, PhoneTranscriptEventSource]:
    """Map each projected phone transcript row to its verified event source.

    The WAV-clock interval is available only for transcript segments carrying
    timeline version ``1`` and valid explicit millisecond bounds. Legacy and
    untimed events still map to their event ID but cannot prove a diarization
    overlap. Call after the phone import receipt and assets have been verified.
    """
    transcript_bytes = _read_file_safe(
        directory / "transcript.jsonl", MAX_DOCUMENT_BYTES
    )
    if hashlib.sha256(transcript_bytes).hexdigest() != doc.source_sha256:
        raise DocumentConflictError(
            "phone transcript source changed during result read"
        )
    events_bytes = _read_file_safe(
        directory / "iphone_events.jsonl", MAX_PHONE_EVENT_BYTES
    )
    try:
        events_text = events_bytes.decode("utf-8")
        transcript_text = transcript_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DocumentConflictError("phone transcript source is invalid") from exc

    phone_lines = []
    seen_ids: set[str] = set()
    source_lines = [line for line in events_text.splitlines() if line]
    for source_line_index, raw_line in enumerate(source_lines):
        if not raw_line.strip():
            raise DocumentConflictError("phone event source is invalid")
        try:
            event = json.loads(raw_line)
        except ValueError as exc:
            raise DocumentConflictError("phone event source is invalid") from exc
        if not isinstance(event, dict):
            raise DocumentConflictError("phone event source is invalid")
        kind = event.get("kind")
        if not isinstance(kind, str):
            kind = event.get("type")
        if not isinstance(kind, str) or kind not in {
            "transcript_segment",
            "transcript",
        }:
            continue
        text = event.get("text")
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            text.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise DocumentConflictError("phone event text is invalid") from exc

        timestamp_seconds = _timestamp_seconds(
            event.get("timestamp"), legacy=kind == "transcript"
        )
        metadata = event.get("metadata")
        if isinstance(metadata, dict):
            raw_elapsed = metadata.get(
                "range_start_ms", metadata.get("capture_offset_ms", "0")
            )
            if not isinstance(raw_elapsed, str) or not _INTEGER_TEXT.fullmatch(
                raw_elapsed
            ):
                raise DocumentConflictError("phone event timing is invalid")
            milliseconds = int(raw_elapsed)
            if not -(1 << 63) <= milliseconds < (1 << 63):
                raise DocumentConflictError("phone event timing is invalid")
        elif kind == "transcript":
            raw_elapsed = event.get("elapsed", 0)
            if type(raw_elapsed) is not int:
                raise DocumentConflictError("phone event timing is invalid")
            milliseconds = raw_elapsed * 1000
        else:
            milliseconds = 0
        seconds = (
            milliseconds // 1000 if milliseconds >= 0 else -((-milliseconds) // 1000)
        )

        event_id = event.get("id")
        if event_id is None and kind == "transcript":
            event_id = f"legacy-{source_line_index + 1}"
        event_id = _event_id(event_id)
        if event_id in seen_ids:
            raise DocumentConflictError("phone transcript event identity is ambiguous")
        seen_ids.add(event_id)
        phone_lines.append(
            (
                event_id,
                max(0, seconds),
                text.strip(),
                timestamp_seconds,
                _timeline_range(metadata) if kind == "transcript_segment" else None,
            )
        )

    transcript_lines = []
    for line_index, raw_line in enumerate(transcript_text.splitlines()):
        if not raw_line.strip():
            continue
        try:
            row = json.loads(raw_line)
        except ValueError as exc:
            raise DocumentConflictError(
                "phone transcript projection is invalid"
            ) from exc
        if not isinstance(row, dict):
            raise DocumentConflictError("phone transcript projection is invalid")
        if row.get("type") == "transcript":
            transcript_lines.append((line_index, row))

    if len(phone_lines) != len(transcript_lines):
        raise DocumentConflictError("phone transcript no longer matches its events")
    result: dict[int, PhoneTranscriptEventSource] = {}
    for (
        event_id,
        elapsed,
        text,
        timestamp_seconds,
        range_ms,
    ), (line_index, row) in zip(phone_lines, transcript_lines, strict=True):
        raw_timestamp = row.get("timestamp")
        row_timestamp_seconds = _timestamp_seconds(raw_timestamp, legacy=False)
        if (
            row.get("text") != text
            or type(row.get("elapsed")) is not int
            or row["elapsed"] != elapsed
            or row.get("source") != "mic"
            or row_timestamp_seconds != timestamp_seconds
        ):
            raise DocumentConflictError("phone transcript no longer matches its events")
        result[line_index] = PhoneTranscriptEventSource(event_id, range_ms)
    return result
