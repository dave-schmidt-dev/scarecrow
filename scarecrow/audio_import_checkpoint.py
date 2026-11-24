"""Durable, audio-bound chunk checkpoints for file import transcription."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.audio_import_errors import AudioImportCheckpointError

CHECKPOINT_FILE = "transcription_checkpoint.jsonl"
CHECKPOINT_SCHEMA_VERSION = 1
MAX_CHECKPOINT_BYTES = 256 * 1024 * 1024
MAX_CHECKPOINT_LINE_BYTES = 1024 * 1024


@dataclass(frozen=True, slots=True)
class CheckpointRow:
    """One durable chunk result, including gate rejections and silence."""

    chunk_index: int
    start_frame: int
    end_frame: int
    disposition: str
    event: dict[str, object] | None
    row_sha256: str

    def to_wire(self) -> dict[str, object]:
        return {
            "type": "chunk",
            "chunk_index": self.chunk_index,
            "start_frame": self.start_frame,
            "end_frame": self.end_frame,
            "disposition": self.disposition,
            "event": self.event,
            "row_sha256": self.row_sha256,
        }


def make_checkpoint_row(
    chunk_index: int,
    start_frame: int,
    end_frame: int,
    disposition: str,
    event: dict[str, object] | None,
) -> CheckpointRow:
    """Create a checkpoint row with a canonical content digest."""
    body = {
        "type": "chunk",
        "chunk_index": chunk_index,
        "start_frame": start_frame,
        "end_frame": end_frame,
        "disposition": disposition,
        "event": event,
    }
    return CheckpointRow(
        chunk_index=chunk_index,
        start_frame=start_frame,
        end_frame=end_frame,
        disposition=disposition,
        event=event,
        row_sha256=canonical_digest(body),
    )


def load_checkpoint(
    path: Path,
    expected_header: dict[str, object],
    audio_frames: int,
    max_chunk_frames: int,
    validate_event: Callable[[dict[str, object], int, int], None],
) -> dict[int, CheckpointRow]:
    """Load and validate cached chunk rows, truncating only a torn tail."""
    _validate_regular_file_if_present(path)
    if not path.exists():
        atomic_write_bytes(path, json_line(expected_header), mode=0o600)
        return {}
    if path.stat().st_size > MAX_CHECKPOINT_BYTES:
        raise AudioImportCheckpointError("audio_import_checkpoint_too_large")

    rows: dict[int, CheckpointRow] = {}
    valid_end = 0
    torn_tail = False
    previous_end = 0
    with path.open("rb") as handle:
        first = handle.readline(MAX_CHECKPOINT_LINE_BYTES + 1)
        if not first.endswith(b"\n"):
            # The header is installed atomically, so a partial first line has
            # no complete chunk result and can safely restart from scratch.
            atomic_write_bytes(path, json_line(expected_header), mode=0o600)
            return {}
        if len(first) > MAX_CHECKPOINT_LINE_BYTES:
            raise AudioImportCheckpointError("audio_import_checkpoint_header_too_large")
        header = decode_json_line(first)
        if header != expected_header:
            raise AudioImportCheckpointError("audio_import_checkpoint_binding_mismatch")
        valid_end = handle.tell()
        while True:
            line = handle.readline(MAX_CHECKPOINT_LINE_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_CHECKPOINT_LINE_BYTES:
                raise AudioImportCheckpointError(
                    "audio_import_checkpoint_row_too_large"
                )
            if not line.endswith(b"\n"):
                torn_tail = True
                break
            row = parse_checkpoint_row(
                decode_json_line(line),
                audio_frames,
                max_chunk_frames,
                validate_event,
            )
            previous = rows.get(row.chunk_index)
            if previous is not None and previous.row_sha256 != row.row_sha256:
                raise AudioImportCheckpointError("audio_import_checkpoint_conflict")
            if previous is None:
                rows[row.chunk_index] = row
            valid_end = handle.tell()

    for expected_index, index in enumerate(sorted(rows)):
        row = rows[index]
        if index != expected_index or row.start_frame < previous_end:
            raise AudioImportCheckpointError("audio_import_checkpoint_sequence_invalid")
        previous_end = row.end_frame
    if torn_tail:
        _truncate_checkpoint(path, valid_end)
    return rows


def parse_checkpoint_row(
    value: object,
    audio_frames: int,
    max_chunk_frames: int,
    validate_event: Callable[[dict[str, object], int, int], None],
) -> CheckpointRow:
    """Validate one wire row and its optional transcript event."""
    if not isinstance(value, dict) or set(value) != {
        "type",
        "chunk_index",
        "start_frame",
        "end_frame",
        "disposition",
        "event",
        "row_sha256",
    }:
        raise AudioImportCheckpointError("audio_import_checkpoint_row_invalid")
    body = {key: value[key] for key in value if key != "row_sha256"}
    try:
        index = strict_int(value["chunk_index"], minimum=0)
        start = strict_int(value["start_frame"], minimum=0)
        end = strict_int(value["end_frame"], minimum=1)
    except (TypeError, ValueError) as exc:
        raise AudioImportCheckpointError("audio_import_checkpoint_row_invalid") from exc
    disposition = value["disposition"]
    event = value["event"]
    digest = value["row_sha256"]
    if (
        value["type"] != "chunk"
        or end <= start
        or end > audio_frames
        or end - start > max_chunk_frames
        or disposition not in {"gate_rejected", "empty", "transcript"}
        or not isinstance(digest, str)
        or digest != canonical_digest(body)
        or ((disposition == "transcript") != isinstance(event, dict))
    ):
        raise AudioImportCheckpointError("audio_import_checkpoint_row_invalid")
    if disposition == "transcript":
        validate_event(event, start, end)
    return CheckpointRow(index, start, end, disposition, event, digest)


def append_checkpoint_row(path: Path, row: CheckpointRow) -> None:
    """Append and fsync exactly one complete chunk row."""
    _validate_regular_file_if_present(path)
    payload = json_line(row.to_wire())
    fd = os.open(
        path,
        os.O_WRONLY | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0),
    )
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AudioImportCheckpointError("audio_import_checkpoint_not_regular")
        offset = 0
        while offset < len(payload):
            offset += os.write(fd, payload[offset:])
        os.fsync(fd)
    finally:
        os.close(fd)


def canonical_digest(value: object) -> str:
    """Digest a JSON value using stable UTF-8 canonical encoding."""
    return hashlib.sha256(canonical_json(value)).hexdigest()


def canonical_json(value: object) -> bytes:
    """Encode a JSON value with deterministic key order and finite numbers."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def json_line(value: object) -> bytes:
    """Encode one compact UTF-8 JSONL record."""
    return (
        json.dumps(
            value,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
        + b"\n"
    )


def decode_json_line(line: bytes) -> object:
    """Decode a complete JSONL row with a typed checkpoint error."""
    try:
        return json.loads(line)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AudioImportCheckpointError(
            "audio_import_checkpoint_json_invalid"
        ) from exc


def strict_int(value: object, *, minimum: int) -> int:
    """Require an integer coordinate without accepting booleans."""
    if type(value) is not int or value < minimum:
        raise ValueError("invalid_integer")
    return value


def _truncate_checkpoint(path: Path, length: int) -> None:
    fd = os.open(path, os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise AudioImportCheckpointError("audio_import_checkpoint_not_regular")
        os.ftruncate(fd, length)
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_regular_file_if_present(path: Path) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise AudioImportCheckpointError("audio_import_checkpoint_invalid") from exc
    if not stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise AudioImportCheckpointError("audio_import_checkpoint_invalid")
