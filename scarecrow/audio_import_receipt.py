"""Typed provenance receipt for generic audio-file imports.

The receipt binds the canonical audio and first transcript. Source-file
identity is an attestation from the Mac importer because source bytes and
paths never cross the runtime bridge.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import struct
from pathlib import Path
from typing import Any

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory

RECEIPT_FILENAME = "audio_import.json"
RECEIPT_SCHEMA_VERSION = 1
AUDIO_FILENAME = "audio_sys.wav"
TRANSCRIPT_FILENAME = "transcript.jsonl"
TRANSCRIPT_INCOMPLETE_FILENAME = "transcript.jsonl.incomplete"
SAMPLE_RATE = 16_000
CHANNELS = 1
SAMPLE_FORMAT = "s16le"
MAX_AUDIO_BYTES = 2 * 1024**3
MAX_TRANSCRIPT_BYTES = 256 * 1024**2
MAX_TRANSCRIPT_LINE_BYTES = 256 * 1024
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_RECORDING_ID = re.compile(
    r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_audioimport_"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z"
)
_RECEIPT_KEYS = frozenset(
    {
        "schema_version",
        "origin",
        "stage_id",
        "intent_id",
        "intent_digest",
        "recording_id",
        "source",
        "audio_file",
        "audio_sha256",
        "audio_bytes",
        "sample_rate",
        "channels",
        "sample_format",
        "frames",
        "transcript_file",
        "transcript_sha256",
        "transcript_bytes",
        "transcript_entries",
        "transcript_segments",
        "speaker_input",
    }
)
_SOURCE_KEYS = frozenset({"sha256", "bytes", "format", "verification"})


def _identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _open_regular(
    directory_fd: int, name: str, max_bytes: int
) -> tuple[int, os.stat_result]:
    if name in {"", ".", ".."} or "/" in name or "\\" in name:
        raise ValueError("invalid_import_artifact_name")
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_size < 0 or info.st_size > max_bytes:
        os.close(fd)
        raise ValueError("invalid_import_artifact")
    if hasattr(os, "getuid") and info.st_uid != os.getuid():
        os.close(fd)
        raise ValueError("import_artifact_owner_mismatch")
    if stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise ValueError("import_artifact_permissions")
    return fd, info


def _read_bounded(fd: int, limit: int) -> bytes:
    chunks = bytearray()
    while len(chunks) <= limit:
        part = os.read(fd, min(1024 * 1024, limit + 1 - len(chunks)))
        if not part:
            break
        chunks.extend(part)
    if len(chunks) > limit:
        raise ValueError("import_artifact_capacity")
    return bytes(chunks)


def _validate_receipt(receipt: Any) -> dict[str, Any]:
    if type(receipt) is not dict or set(receipt) != _RECEIPT_KEYS:
        raise ValueError("invalid_audio_import_receipt_fields")
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1:
        raise ValueError("unsupported_audio_import_receipt")
    if type(receipt["origin"]) is not str or receipt["origin"] != "audio-file-import":
        raise ValueError("invalid_audio_import_origin")
    for name in ("stage_id", "intent_id"):
        if not isinstance(receipt[name], str) or _UUID.fullmatch(receipt[name]) is None:
            raise ValueError("invalid_audio_import_identity")
    for name in ("intent_digest", "audio_sha256", "transcript_sha256"):
        if (
            not isinstance(receipt[name], str)
            or _SHA256.fullmatch(receipt[name]) is None
        ):
            raise ValueError("invalid_audio_import_digest")
    if (
        not isinstance(receipt["recording_id"], str)
        or _RECORDING_ID.fullmatch(receipt["recording_id"]) is None
    ):
        raise ValueError("invalid_audio_import_recording_id")
    source = receipt["source"]
    if type(source) is not dict or set(source) != _SOURCE_KEYS:
        raise ValueError("invalid_audio_import_source")
    if (
        not isinstance(source["sha256"], str)
        or _SHA256.fullmatch(source["sha256"]) is None
        or type(source["bytes"]) is not int
        or not 0 < source["bytes"] <= 2 * 1024**3
        or type(source["format"]) is not str
        or source["format"] not in {"wav", "m4a", "mp3"}
        or type(source["verification"]) is not str
        or source["verification"] != "mac-attested"
    ):
        raise ValueError("invalid_audio_import_source")
    fixed = {
        "audio_file": AUDIO_FILENAME,
        "sample_rate": SAMPLE_RATE,
        "channels": CHANNELS,
        "sample_format": SAMPLE_FORMAT,
        "transcript_file": TRANSCRIPT_FILENAME,
        "speaker_input": "auto_detect",
    }
    for name, value in fixed.items():
        actual = receipt[name]
        if type(value) is int:
            if type(actual) is not int or actual != value:
                raise ValueError("invalid_audio_import_format")
        elif type(actual) is not str or actual != value:
            raise ValueError("invalid_audio_import_format")
    integer_bounds = {
        "audio_bytes": (1, MAX_AUDIO_BYTES),
        "frames": (1, MAX_AUDIO_BYTES // 2),
        "transcript_bytes": (1, MAX_TRANSCRIPT_BYTES),
        "transcript_entries": (1, 1_000_000),
        "transcript_segments": (0, 1_000_000),
    }
    for name, (minimum, maximum) in integer_bounds.items():
        value = receipt[name]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError("invalid_audio_import_count")
    if receipt["transcript_segments"] > receipt["transcript_entries"]:
        raise ValueError("invalid_audio_import_counts")
    return receipt


def _audio_info(
    directory_fd: int, receipt: dict[str, Any], verify_digest: bool
) -> None:
    fd, before = _open_regular(directory_fd, AUDIO_FILENAME, MAX_AUDIO_BYTES)
    try:
        if before.st_size != receipt["audio_bytes"]:
            raise ValueError("audio_import_audio_size_mismatch")
        header = os.pread(fd, 44, 0)
        if len(header) != 44 or before.st_size != 44 + 2 * receipt["frames"]:
            raise ValueError("invalid_audio_import_wav")
        try:
            riff, riff_size, wave_id = struct.unpack_from("<4sI4s", header, 0)
            fmt, fmt_size, encoding, channels, rate, byte_rate, block_align, bits = (
                struct.unpack_from("<4sIHHIIHH", header, 12)
            )
            data, data_bytes = struct.unpack_from("<4sI", header, 36)
        except struct.error as exc:
            raise ValueError("invalid_audio_import_wav") from exc
        if (
            riff != b"RIFF"
            or riff_size != before.st_size - 8
            or wave_id != b"WAVE"
            or fmt != b"fmt "
            or fmt_size != 16
            or encoding != 1
            or channels != CHANNELS
            or rate != SAMPLE_RATE
            or byte_rate != SAMPLE_RATE * 2
            or block_align != 2
            or bits != 16
            or data != b"data"
            or data_bytes != receipt["frames"] * 2
        ):
            raise ValueError("audio_import_wav_metadata_mismatch")
        if verify_digest:
            digest = hashlib.sha256()
            os.lseek(fd, 0, os.SEEK_SET)
            while True:
                block = os.read(fd, 1024 * 1024)
                if not block:
                    break
                digest.update(block)
            if digest.hexdigest() != receipt["audio_sha256"]:
                raise ValueError("audio_import_audio_digest_mismatch")
        if _identity(os.fstat(fd)) != _identity(before):
            raise ValueError("audio_import_audio_changed_during_read")
    finally:
        os.close(fd)


def _transcript_info(
    directory_fd: int,
    receipt: dict[str, Any],
    *,
    include_events: bool,
) -> list[dict[str, Any]] | None:
    fd, before = _open_regular(directory_fd, TRANSCRIPT_FILENAME, MAX_TRANSCRIPT_BYTES)
    rows: list[dict[str, Any]] | None = [] if include_events else None
    digest = hashlib.sha256()
    line_count = transcript_count = 0
    previous_end = 0
    speaker_note_count = 0
    expected_note = {"type": "note", "tag": "SPEAKERS", "text": ""}
    try:
        with os.fdopen(os.dup(fd), "rb") as handle:
            while True:
                line = handle.readline(MAX_TRANSCRIPT_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_TRANSCRIPT_LINE_BYTES or not line.endswith(b"\n"):
                    raise ValueError("invalid_audio_import_transcript_line")
                digest.update(line)
                line_count += 1
                try:
                    event = json.loads(line)
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise ValueError("invalid_audio_import_transcript_json") from exc
                if type(event) is not dict:
                    raise ValueError("invalid_audio_import_transcript_event")
                if event.get("type") == "note" and event.get("tag") == "SPEAKERS":
                    speaker_note_count += 1
                    if line_count != 1 or event != expected_note:
                        raise ValueError("invalid_audio_import_speaker_input")
                elif event.get("type") == "transcript":
                    if event.get("source") != "sys":
                        raise ValueError("invalid_audio_import_transcript_source")
                    audio_range = event.get("import_audio_range")
                    if type(audio_range) is not dict or set(audio_range) != {
                        "start_frame",
                        "end_frame",
                        "precision",
                    }:
                        raise ValueError("invalid_audio_import_range")
                    start, end, precision = (
                        audio_range["start_frame"],
                        audio_range["end_frame"],
                        audio_range["precision"],
                    )
                    if (
                        type(start) is not int
                        or type(end) is not int
                        or not 0 <= start < end <= receipt["frames"]
                        or start < previous_end
                        or precision not in {"word_timed", "stt_chunk"}
                    ):
                        raise ValueError("invalid_audio_import_range")
                    previous_end = end
                    transcript_count += 1
                else:
                    raise ValueError("invalid_audio_import_transcript_event")
                if rows is not None:
                    rows.append(event)
        after = os.fstat(fd)
        if _identity(after) != _identity(before):
            raise ValueError("audio_import_transcript_changed_during_read")
        if (
            before.st_size != receipt["transcript_bytes"]
            or digest.hexdigest() != receipt["transcript_sha256"]
            or line_count != receipt["transcript_entries"]
            or transcript_count != receipt["transcript_segments"]
            or speaker_note_count != 1
        ):
            raise ValueError("audio_import_transcript_receipt_mismatch")
    finally:
        os.close(fd)
    return rows


def validate_audio_import(
    directory: Path,
    *,
    intent_id: str | None = None,
    intent_digest: str | None = None,
    verify_audio: bool = True,
    include_transcript_events: bool = False,
) -> dict[str, Any]:
    """Read and verify the import receipt, canonical WAV and first transcript.

    Args:
        directory: Published recording directory or private publication stage.
        intent_id: Optional expected immutable job identity.
        intent_digest: Optional expected job-manifest digest.
        verify_audio: Hash the entire audio file; disable only for read-only
            projections that verify the hash immediately before playback.
        include_transcript_events: Include validated transcript events in the
            returned in-memory mapping for turn-range projection.

    Raises:
        ValueError: The receipt or a bound artifact is invalid.
        OSError: A required artifact cannot be safely opened or read.
    """
    if type(verify_audio) is not bool or type(include_transcript_events) is not bool:
        raise TypeError("audio_import_validation_options_must_be_boolean")
    path = Path(directory)
    if path.is_symlink() or not path.is_dir():
        raise ValueError("invalid_audio_import_directory")
    directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(directory_fd).st_mode) & 0o022:
            raise ValueError("audio_import_directory_permissions")
        receipt_fd, receipt_stat = _open_regular(
            directory_fd, RECEIPT_FILENAME, 64 * 1024
        )
        try:
            raw = _read_bounded(receipt_fd, 64 * 1024)
            if _identity(os.fstat(receipt_fd)) != _identity(receipt_stat):
                raise ValueError("audio_import_receipt_changed_during_read")
        finally:
            os.close(receipt_fd)
        try:
            receipt = _validate_receipt(
                json.loads(raw, object_pairs_hook=_unique_object)
            )
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid_audio_import_receipt_json") from exc
        if intent_id is not None and receipt["intent_id"] != intent_id:
            raise ValueError("audio_import_intent_mismatch")
        if intent_digest is not None and receipt["intent_digest"] != intent_digest:
            raise ValueError("audio_import_intent_digest_mismatch")
        _audio_info(directory_fd, receipt, verify_audio)
        rows = _transcript_info(
            directory_fd, receipt, include_events=include_transcript_events
        )
        if rows is not None:
            receipt = {**receipt, "transcript_events": rows}
        return receipt
    finally:
        os.close(directory_fd)


def write_audio_import_receipt(
    directory: Path, receipt: dict[str, Any]
) -> dict[str, Any]:
    """Durably write a receipt and re-open it through the full validator."""
    path = Path(directory)
    normalized = _validate_receipt(receipt)
    raw = (
        json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    atomic_write_bytes(path / RECEIPT_FILENAME, raw, mode=0o600)
    fsync_directory(path)
    return validate_audio_import(
        path,
        intent_id=normalized["intent_id"],
        intent_digest=normalized["intent_digest"],
    )


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON keys rather than validating a shadowed value."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_audio_import_receipt_key")
        result[key] = value
    return result


def is_audio_import_address(address: str) -> bool:
    """Return whether a single library address is reserved for imports."""
    return isinstance(address, str) and _RECORDING_ID.fullmatch(address) is not None


__all__ = [
    "AUDIO_FILENAME",
    "CHANNELS",
    "MAX_AUDIO_BYTES",
    "MAX_TRANSCRIPT_BYTES",
    "RECEIPT_FILENAME",
    "RECEIPT_SCHEMA_VERSION",
    "SAMPLE_FORMAT",
    "SAMPLE_RATE",
    "TRANSCRIPT_FILENAME",
    "is_audio_import_address",
    "validate_audio_import",
    "write_audio_import_receipt",
]
