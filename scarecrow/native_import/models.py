"""
Exceptions, transport-neutral enums/dataclasses, and the low-level canonical-
JSON/hash/atomic-IO codec helpers every other module in this package builds on.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path


class NativeImportError(RuntimeError):
    """A phone package could not be committed without risking data loss."""


class NativeImportContentError(NativeImportError):
    """Terminal invalid package content that is safe to acknowledge once quarantined."""

    disposition = "content-invalid"


class NativeImportRetryableIOError(NativeImportError):
    """Retryable storage failure that must not advance transport state."""

    disposition = "retryable-io"


class ChangeKind(StrEnum):
    """Cloud-zone change classes relevant to the Mac receiver."""

    PACKAGE = "package"
    ACKNOWLEDGEMENT = "acknowledgement"
    DELETION = "deletion"
    UNKNOWN = "unknown"


class TerminalDisposition(StrEnum):
    """Durable outcomes that permit a zone cursor to advance."""

    IMPORTED = "imported"
    DUPLICATE = "duplicate"
    QUARANTINED = "quarantined"
    IGNORED_ACKNOWLEDGEMENT = "ignored-acknowledgement"
    NOTED_DELETION = "noted-deletion"
    IGNORED_UNKNOWN = "ignored-unknown"


@dataclass(frozen=True)
class PhonePackage:
    """Validated identity and closed assets supplied by the native receiver."""

    session_id: str
    manifest_digest: str
    created_at: datetime
    audio_path: Path
    audio_sha256: str
    audio_bytes: int
    events_path: Path | None = None
    events_sha256: str | None = None
    events_bytes: int | None = None


@dataclass(frozen=True)
class ImportResult:
    """Terminal local disposition for one phone package."""

    disposition: TerminalDisposition
    session_dir: Path | None
    reason: str | None = None
    receipt_data: bytes | None = None


@dataclass(frozen=True)
class ZoneChange:
    """Transport-neutral description of one changed or deleted zone record."""

    record_name: str
    record_type: str | None = None
    deleted: bool = False

    @property
    def kind(self) -> ChangeKind:
        if self.deleted:
            return ChangeKind.DELETION
        if self.record_type == "SessionAck":
            return ChangeKind.ACKNOWLEDGEMENT
        if self.record_type in {"SessionManifest", "SessionChunk", "SessionEvents"}:
            return ChangeKind.PACKAGE
        return ChangeKind.UNKNOWN


def _canonical_json(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")


_KNOWN_EVENT_KINDS = frozenset(
    {"transcript_segment", "note", "context", "task", "speaker_hint", "lifecycle"}
)
_LEGACY_EVENT_KIND_ALIASES = {"transcript": "transcript_segment"}
_TIMING_METADATA_KEYS = frozenset(
    {"range_start_ms", "range_end_ms", "capture_offset_ms", "commit_sequence"}
)
_SOURCE_ID_KEYS = ("annotation_source_id", "source_id", "source")
CANONICAL_EVENTS_NAME = "iphone_events.jsonl"
LEGACY_TRANSCRIPT_NAME = "transcript.jsonl"


def _canonical_event_json(data: object) -> bytes:
    """Encode event rows in the Swift-compatible canonical JSON profile."""
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _known_event_kind(value: object) -> str | None:
    """Return a canonical known kind while retaining legacy transcript rows."""
    if not isinstance(value, str):
        return None
    canonical = _LEGACY_EVENT_KIND_ALIASES.get(value, value)
    return canonical if canonical in _KNOWN_EVENT_KINDS else None


def _validate_event_metadata(event: dict[str, object], number: int) -> None:
    """Reject malformed metadata before a known row reaches projection."""
    metadata = event.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise NativeImportContentError(
            f"events line {number} metadata is not an object"
        )

    values: dict[str, object] = dict(event)
    if isinstance(metadata, dict):
        values.update(metadata)
    for key in _TIMING_METADATA_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
            raise NativeImportContentError(f"events line {number} has invalid {key}")
    start = values.get("range_start_ms")
    end = values.get("range_end_ms")
    if isinstance(start, str) and isinstance(end, str) and int(start) > int(end):
        raise NativeImportContentError(
            f"events line {number} has an invalid millisecond range"
        )
    for key in _SOURCE_ID_KEYS:
        value = values.get(key)
        if value is None:
            continue
        if not isinstance(value, str):
            raise NativeImportContentError(
                f"events line {number} has invalid annotation source ID"
            )
        normalized = value.strip()
        if not normalized or len(normalized) > 128:
            raise NativeImportContentError(
                f"events line {number} has invalid annotation source ID"
            )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with temp.open("wb") as handle:
        handle.write(_canonical_json(value))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
