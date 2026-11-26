"""Bounded source identity and explicit-path parsing for recording trash."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import time
from pathlib import Path

from .recording_document import DocumentConflictError, DocumentValidationError
from .session_layout import RECORDING_DOCUMENT_LOCK, state_dir

TRASH_SOURCE_EXCLUDED = frozenset(
    {
        ".scarecrow-trash-action.json",
        *RECORDING_DOCUMENT_LOCK.relative_names(),
        ".active.claim.lock",
    }
)

MAX_SOURCE_BYTES = 16 * 1024**3
MAX_SOURCE_SECONDS = 15.0
MAX_SOURCE_ENTRIES = 8192
MAX_SOURCE_FILES = 4096
MAX_SOURCE_DEPTH = 8


def source_identity(
    directory: Path,
    *,
    require_transcript: bool = True,
    expected_phone_import_receipt_sha256: str | None = None,
    excluded_paths: frozenset[str] = TRASH_SOURCE_EXCLUDED,
    max_bytes: int = MAX_SOURCE_BYTES,
    max_seconds: float = MAX_SOURCE_SECONDS,
    max_entries: int = MAX_SOURCE_ENTRIES,
    max_files: int = MAX_SOURCE_FILES,
    max_depth: int = MAX_SOURCE_DEPTH,
) -> tuple[str, str]:
    """Hash exact bounded regular-file manifest, excluding token and lock files.

    SHA256 compact sorted-key JSON [{path,size,sha256},...], sorted POSIX path.
    Limit exhaustion refuses admission; it never produces an approximate digest.
    ``require_transcript=False`` is reserved for receipt-verified phone imports.
    When supplied, the expected receipt digest must match the hashed manifest.
    """
    if type(require_transcript) is not bool:
        raise DocumentValidationError("transcript requirement must be boolean")
    if expected_phone_import_receipt_sha256 is not None and (
        not isinstance(expected_phone_import_receipt_sha256, str)
        or len(expected_phone_import_receipt_sha256) != 64
        or any(
            char not in "0123456789abcdef"
            for char in expected_phone_import_receipt_sha256
        )
    ):
        raise DocumentValidationError("invalid phone import receipt digest")
    if not directory.is_absolute() or any(
        p.is_symlink() for p in (directory, *directory.parents)
    ):
        raise DocumentValidationError("Trash source must not traverse symlinks")
    state_dir(directory)
    started, total, entries = time.monotonic(), 0, 0
    manifest, directories_seen, files_seen = [], {}, {}

    def stamp(path: Path) -> tuple[int, int, int, int, int]:
        item = path.lstat()
        return item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_mode

    for current, directories, files in os.walk(directory, followlinks=False):
        current = Path(current)
        if len(current.relative_to(directory).parts) > max_depth:
            raise DocumentValidationError("Trash source depth exceeds bound")
        directories_seen[current] = stamp(current)
        if not stat.S_ISDIR(directories_seen[current][4]):
            raise DocumentValidationError("Trash source is not a regular directory")
        for name in directories + files:
            entries += 1
            if entries > max_entries or time.monotonic() - started > max_seconds:
                raise DocumentValidationError("Trash source entry/time bound exceeded")
            path = current / name
            if path.is_symlink():
                raise DocumentValidationError("Trash source contains symlink")
        for name in files:
            path = current / name
            relative = path.relative_to(directory).as_posix()
            if relative in excluded_paths:
                continue
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                before = os.fstat(fd)
                if not stat.S_ISREG(before.st_mode) or not before.st_mode & 0o444:
                    raise DocumentValidationError("Trash source contains special file")
                digest = hashlib.sha256()
                while chunk := os.read(fd, 1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes or time.monotonic() - started > max_seconds:
                        raise DocumentValidationError(
                            "Trash source byte/time bound exceeded"
                        )
                    digest.update(chunk)
                after = os.fstat(fd)
                expected = (
                    before.st_dev,
                    before.st_ino,
                    before.st_size,
                    before.st_mtime_ns,
                    before.st_mode,
                )
                actual = (
                    after.st_dev,
                    after.st_ino,
                    after.st_size,
                    after.st_mtime_ns,
                    after.st_mode,
                )
                if expected != actual or stamp(path) != actual:
                    raise DocumentConflictError("Trash source changed while hashing")
                files_seen[path] = actual
                manifest.append(
                    {
                        "path": relative,
                        "size": after.st_size,
                        "sha256": digest.hexdigest(),
                    }
                )
                if len(manifest) > max_files:
                    raise DocumentValidationError("Trash source manifest exceeds bound")
            finally:
                os.close(fd)
    if not directories_seen or any(
        stamp(path) != value
        for path, value in (*directories_seen.items(), *files_seen.items())
    ):
        raise DocumentConflictError("Trash source tree changed while hashing")
    manifest.sort(key=lambda item: item["path"])
    if require_transcript and not any(
        item["path"] == "transcript.jsonl" for item in manifest
    ):
        raise DocumentValidationError("Trash source transcript missing")
    receipt_entry = next(
        (item for item in manifest if item["path"] == "phone_import.json"), None
    )
    if not require_transcript and receipt_entry is None:
        raise DocumentValidationError("Trash source phone import receipt missing")
    if expected_phone_import_receipt_sha256 is not None and (
        receipt_entry is None
        or receipt_entry["sha256"] != expected_phone_import_receipt_sha256
    ):
        raise DocumentConflictError("Trash phone import receipt digest changed")
    info = directories_seen[directory]
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest(), f"{info[0]}:{info[1]}"


def trash_location(value: object) -> Path:
    """Parse a local path or file URL and require explicit absolute location."""
    from urllib.parse import unquote, urlsplit

    parsed = urlsplit(str(value))
    raw = str(value)
    if parsed.scheme:
        if (
            parsed.scheme != "file"
            or parsed.netloc not in {"", "localhost"}
            or parsed.query
            or parsed.fragment
        ):
            raise DocumentValidationError("invalid local recovery URL")
        raw = unquote(parsed.path)
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise DocumentValidationError("explicit absolute local location required")
    return path


__all__ = [
    "MAX_SOURCE_BYTES",
    "MAX_SOURCE_DEPTH",
    "MAX_SOURCE_ENTRIES",
    "MAX_SOURCE_FILES",
    "MAX_SOURCE_SECONDS",
    "TRASH_SOURCE_EXCLUDED",
    "source_identity",
    "trash_location",
]
