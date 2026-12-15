"""Private filesystem helpers for generic audio-import jobs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import struct
import threading
from pathlib import Path
from typing import Any

from scarecrow.atomic_io import atomic_write_bytes
from scarecrow.audio_import_receipt import MAX_AUDIO_BYTES, SAMPLE_RATE
from scarecrow.transcription_models import is_not_ready_reason

INBOX_NAME = ".audio_import_inbox"
JOBS_NAME = ".audio_import_jobs"
MAP_NAME = ".stage-map"
LOCK_NAME = ".audio-import.lock"
JOB_FILENAME = "import_job.json"
CLAIM_FILENAME = "claim.json"
STAGED_SESSION_NAME = "recording.tmp"
DURATION_FRAME_LIMIT = 8 * 60 * 60 * SAMPLE_RATE
IMPORT_FREE_SPACE_FLOOR = 5 * 1024**3
MAX_JOBS = 16
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
FORMATS = frozenset({"wav", "m4a", "mp3"})
TERMINAL_STATES = frozenset({"completed", "cancelled"})


def canonical(value: object) -> bytes:
    """Encode a deterministic, compact JSON value."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def safe_uuid(value: object) -> str:
    """Require a canonical lowercase UUID string."""
    if not isinstance(value, str) or UUID_RE.fullmatch(value) is None:
        raise ValueError("invalid_audio_import_id")
    return value


def safe_digest(value: object, code: str) -> str:
    """Require a lowercase SHA-256 string."""
    if not isinstance(value, str) or SHA256_RE.fullmatch(value) is None:
        raise ValueError(code)
    return value


def file_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Return metadata used to detect replacement or mutation during reads."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def read_regular(path: Path, *, maximum: int) -> bytes:
    """Read one private regular metadata file without following symlinks."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > maximum:
            raise ValueError("invalid_audio_import_metadata_file")
        if stat.S_IMODE(before.st_mode) & 0o077:
            raise ValueError("audio_import_metadata_permissions")
        raw = bytearray()
        while len(raw) <= maximum:
            block = os.read(fd, min(65536, maximum + 1 - len(raw)))
            if not block:
                break
            raw.extend(block)
        after = os.fstat(fd)
        if len(raw) > maximum or file_identity(before) != file_identity(after):
            raise ValueError("audio_import_metadata_changed")
        return bytes(raw)
    finally:
        os.close(fd)


def write_json(path: Path, value: dict[str, Any]) -> None:
    """Atomically persist a private bounded metadata record."""
    atomic_write_bytes(path, canonical(value) + b"\n", mode=0o600)


def load_json(path: Path, *, maximum: int = 256 * 1024) -> dict[str, Any]:
    """Load a private JSON object with a strict size ceiling."""
    try:
        value = json.loads(read_regular(path, maximum=maximum))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid_audio_import_metadata") from exc
    if type(value) is not dict:
        raise ValueError("invalid_audio_import_metadata")
    return value


def ensure_private_directory(path: Path) -> None:
    """Create or verify a current-user-only directory."""
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    info = os.lstat(path)
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_ISLNK(info.st_mode)
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
        or stat.S_IMODE(info.st_mode) & 0o077
    ):
        raise ValueError("unsafe_audio_import_directory")


def available_bytes(directory: Path) -> int:
    """Return free bytes on the filesystem containing the import root."""
    return shutil.disk_usage(directory).free


def validate_audio_header(
    fd: int, *, expected_frames: int, expected_bytes: int
) -> None:
    """Require the exact mono PCM16 RIFF layout emitted by the Mac importer."""
    header = os.pread(fd, 44, 0)
    if len(header) != 44 or expected_bytes != 44 + expected_frames * 2:
        raise ValueError("invalid_audio_import_wav")
    try:
        riff, riff_size, wave_id = struct.unpack_from("<4sI4s", header, 0)
        fmt, fmt_size, encoding, channels, rate, byte_rate, align, bits = (
            struct.unpack_from("<4sIHHIIHH", header, 12)
        )
        data, data_size = struct.unpack_from("<4sI", header, 36)
    except struct.error as exc:
        raise ValueError("invalid_audio_import_wav") from exc
    if (
        riff != b"RIFF"
        or riff_size != expected_bytes - 8
        or wave_id != b"WAVE"
        or fmt != b"fmt "
        or fmt_size != 16
        or encoding != 1
        or channels != 1
        or rate != SAMPLE_RATE
        or byte_rate != SAMPLE_RATE * 2
        or align != 2
        or bits != 16
        or data != b"data"
        or data_size != expected_frames * 2
    ):
        raise ValueError("audio_import_wav_metadata_mismatch")


def hash_fd(fd: int, cancel: threading.Event) -> str:
    """Hash one already-open file and honor cancellation between blocks."""
    os.lseek(fd, 0, os.SEEK_SET)
    digest = hashlib.sha256()
    while True:
        if cancel.is_set():
            raise InterruptedError("audio_import_cancelled")
        block = os.read(fd, 1024 * 1024)
        if not block:
            break
        digest.update(block)
    return digest.hexdigest()


def import_error_code(exc: Exception) -> str:
    """Return a bounded, path-free code for the native bridge and status row."""
    if isinstance(exc, InterruptedError):
        return "import_cancelled"
    name = str(exc)
    known = {
        "audio_import_stage_missing",
        "audio_import_stage_replaced",
        "audio_import_audio_digest_mismatch",
        "audio_import_audio_size_mismatch",
        "audio_import_wav_metadata_mismatch",
        "audio_import_free_space_floor",
        "transcription_unavailable",
        "transcription_snapshot_invalid",
        "audio_import_transcription_cancelled",
        "audio_import_transcription_result_mismatch",
    }
    if name in known:
        return name
    # A selected model that is not installed keeps its own recovery code.
    code = name.split(":", 1)[0]
    if code.startswith("cohere_") and is_not_ready_reason(code):
        return code
    if "transcrib" in name.lower() or "speech" in name.lower():
        return "transcription_unavailable"
    return "audio_import_failed"


__all__ = [
    "CLAIM_FILENAME",
    "DURATION_FRAME_LIMIT",
    "FORMATS",
    "IMPORT_FREE_SPACE_FLOOR",
    "INBOX_NAME",
    "JOBS_NAME",
    "JOB_FILENAME",
    "LOCK_NAME",
    "MAP_NAME",
    "MAX_AUDIO_BYTES",
    "MAX_JOBS",
    "SHA256_RE",
    "STAGED_SESSION_NAME",
    "TERMINAL_STATES",
    "UUID_RE",
    "available_bytes",
    "canonical",
    "ensure_private_directory",
    "file_identity",
    "hash_fd",
    "import_error_code",
    "load_json",
    "read_regular",
    "safe_digest",
    "safe_uuid",
    "validate_audio_header",
    "write_json",
]
