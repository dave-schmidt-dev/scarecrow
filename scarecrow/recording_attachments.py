"""Saved recording file attachments and their revisioned manifest.

Attached files are recording content: they live in ``<recording>/attachments``
in both layouts, while the manifest is a state file (``attachments.json``)
that follows the recording's state directory. The store never reads transcript
content and writes no model-visible state.

A corrupt or unknown-schema manifest fails closed with
:class:`DocumentCorruptError` and is never overwritten.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
import threading
import uuid
from dataclasses import replace
from pathlib import Path

from scarecrow.atomic_io import (
    atomic_write_text,
    fsync_directory,
    full_fsync,
    rename_noreplace,
)
from scarecrow.recording_attachment_manifest import (
    ALLOWED_EXTENSIONS,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    MAX_MANIFEST_BYTES,
    MAX_NAME_CHARS,
    MAX_STORED_NAME_BYTES,
    MESSAGE_NOT_FOUND,
    MESSAGE_SOURCE_CHANGED,
    MESSAGE_SOURCE_INVALID,
    MESSAGE_TOO_LARGE,
    MESSAGE_TOO_MANY,
    MESSAGE_UNSUPPORTED_TYPE,
    SCHEMA,
    AttachmentDocument,
    AttachmentInvalidSourceError,
    AttachmentItem,
    AttachmentLimitError,
    AttachmentSourceChangedError,
    AttachmentTooLargeError,
    AttachmentUnsupportedTypeError,
    allowed_extension,
    now_utc,
    read_regular_bounded,
    reject_json_constant,
    sanitize_name,
    stored_name,
    validate_manifest,
)
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentValidationError,
)
from scarecrow.session_layout import ATTACHMENTS, attachments_dir

__all__ = [
    "ALLOWED_EXTENSIONS",
    "MAX_ATTACHMENTS",
    "MAX_ATTACHMENT_BYTES",
    "MAX_MANIFEST_BYTES",
    "MAX_NAME_CHARS",
    "MAX_STORED_NAME_BYTES",
    "SCHEMA",
    "AttachmentDocument",
    "AttachmentInvalidSourceError",
    "AttachmentItem",
    "AttachmentLimitError",
    "AttachmentSourceChangedError",
    "AttachmentStore",
    "AttachmentTooLargeError",
    "AttachmentUnsupportedTypeError",
]

COPY_CHUNK_BYTES = 1024 * 1024
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(session_dir: Path) -> threading.Lock:
    key = str(Path(session_dir).absolute())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _ensure_attachments_dir(path: Path) -> None:
    created = False
    try:
        os.mkdir(path, 0o700)
        created = True
    except FileExistsError:
        pass
    except OSError:
        raise DocumentValidationError("The attachments folder can't be used.") from None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise DocumentValidationError("The attachments folder can't be used.") from None
    try:
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            raise DocumentValidationError("The attachments folder can't be used.")
        os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    if created:
        fsync_directory(path.parent)


def _open_source(source_path: Path | str) -> tuple[int, int, str]:
    try:
        raw = os.fspath(source_path)
    except TypeError:
        raise AttachmentInvalidSourceError(MESSAGE_SOURCE_INVALID) from None
    if not isinstance(raw, str) or not raw or not os.path.isabs(raw):
        raise AttachmentInvalidSourceError(MESSAGE_SOURCE_INVALID)
    raw_name = os.path.basename(raw)
    if not raw_name or raw_name in (".", ".."):
        raise AttachmentInvalidSourceError(MESSAGE_SOURCE_INVALID)
    if not allowed_extension(raw_name):
        raise AttachmentUnsupportedTypeError(MESSAGE_UNSUPPORTED_TYPE)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(raw, flags)
    except (OSError, ValueError):
        raise AttachmentInvalidSourceError(MESSAGE_SOURCE_INVALID) from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise AttachmentInvalidSourceError(MESSAGE_SOURCE_INVALID)
        if info.st_size > MAX_ATTACHMENT_BYTES:
            raise AttachmentTooLargeError(MESSAGE_TOO_LARGE)
        return fd, info.st_size, raw_name
    except BaseException:
        os.close(fd)
        raise


def _hash_fd(fd: int, expected_size: int) -> str:
    digest = hashlib.sha256()
    total = 0
    while True:
        chunk = os.read(fd, COPY_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > expected_size:
            raise AttachmentSourceChangedError(MESSAGE_SOURCE_CHANGED)
        digest.update(chunk)
    after = os.fstat(fd)
    if total != expected_size or after.st_size != expected_size:
        raise AttachmentSourceChangedError(MESSAGE_SOURCE_CHANGED)
    return digest.hexdigest()


def _item_available(directory: Path, item: AttachmentItem) -> bool:
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return False
        info = os.lstat(directory / item.stored_name)
    except OSError:
        return False
    # Size may differ from the manifest: the owner can edit an attached file.
    return stat.S_ISREG(info.st_mode)


def _copy_is_intact(directory: Path, item: AttachmentItem) -> bool:
    """Return True when the stored copy still has the content it was added with."""
    if not _item_available(directory, item):
        return False
    try:
        fd = os.open(directory / item.stored_name, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        return _hash_fd(fd, item.bytes) == item.sha256
    except (AttachmentSourceChangedError, OSError):
        return False
    finally:
        os.close(fd)


class AttachmentStore:
    """Revisioned persistence store for one recording's file attachments."""

    def __init__(self, session_dir: Path | str) -> None:
        self._session_dir = Path(session_dir)

    @property
    def attachments_dir(self) -> Path:
        """Return the recording-root directory holding attached files."""
        return attachments_dir(self._session_dir)

    def load(self) -> AttachmentDocument:
        """Load the manifest and report each item's on-disk availability.

        Never creates the attachments folder or manifest.

        Raises:
            DocumentCorruptError: When the manifest is a symlink, unreadable,
                malformed, oversized, or has an unknown schema or invalid row.
        """
        path = ATTACHMENTS.at(self._session_dir)
        try:
            raw = read_regular_bounded(path, MAX_MANIFEST_BYTES)
        except FileNotFoundError:
            if os.path.lexists(path):
                raise DocumentCorruptError(
                    "attachments manifest is a broken symlink"
                ) from None
            return AttachmentDocument()
        except DocumentCorruptError:
            raise
        except OSError:
            raise DocumentCorruptError("attachments manifest is unreadable") from None
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=reject_json_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise DocumentCorruptError("attachments manifest is malformed") from None
        document = validate_manifest(data)
        directory = self.attachments_dir
        items = tuple(
            replace(item, available=_item_available(directory, item))
            for item in document.items
        )
        return AttachmentDocument(
            schema=document.schema, revision=document.revision, items=items
        )

    def add(self, source_path: Path | str) -> AttachmentItem:
        """Copy one source file into the recording's attachments folder.

        A file whose SHA-256 is already attached returns the existing item
        without copying, as long as the stored copy is unchanged. A row whose
        stored copy is gone is replaced by the new one. The manifest is written
        only after the copied file is fsynced, exclusively
        renamed into place, and the folder is fsynced.

        Raises:
            AttachmentUnsupportedTypeError: Extension not allowlisted.
            AttachmentInvalidSourceError: Not an absolute regular file.
            AttachmentTooLargeError: File exceeds the per-file byte limit.
            AttachmentLimitError: Recording already holds the maximum count.
            AttachmentSourceChangedError: Source size changed during copying.
            DocumentCorruptError: Existing manifest is corrupt (never replaced).
        """
        with _lock_for(self._session_dir):
            current = self.load()
            fd, source_size, raw_name = _open_source(source_path)
            try:
                display_name = sanitize_name(raw_name)
                prefetched_hash: str | None = None
                if current.items:
                    prefetched_hash = _hash_fd(fd, source_size)
                    same = [i for i in current.items if i.sha256 == prefetched_hash]
                    for item in same:
                        if _copy_is_intact(self.attachments_dir, item):
                            return item
                    kept = tuple(
                        item
                        for item in current.items
                        if item.available or item not in same
                    )
                    current = replace(current, items=kept)
                    os.lseek(fd, 0, os.SEEK_SET)
                if len(current.items) >= MAX_ATTACHMENTS:
                    raise AttachmentLimitError(MESSAGE_TOO_MANY)
                return self._store_file(
                    fd, display_name, source_size, prefetched_hash, current
                )
            finally:
                os.close(fd)

    def remove(self, attachment_id: str) -> AttachmentDocument:
        """Drop one attachment manifest row without deleting its file.

        Raises:
            DocumentNotFoundError: No row has that id.
            DocumentCorruptError: Manifest is corrupt (never replaced).
        """
        if not isinstance(attachment_id, str) or not attachment_id:
            raise DocumentNotFoundError(MESSAGE_NOT_FOUND)
        with _lock_for(self._session_dir):
            current = self.load()
            if not any(item.id == attachment_id for item in current.items):
                raise DocumentNotFoundError(MESSAGE_NOT_FOUND)
            remaining = tuple(
                item for item in current.items if item.id != attachment_id
            )
            self._write_manifest(current.revision + 1, remaining)
            return AttachmentDocument(revision=current.revision + 1, items=remaining)

    def _store_file(
        self,
        source_fd: int,
        display_name: str,
        source_size: int,
        prefetched_hash: str | None,
        current: AttachmentDocument,
    ) -> AttachmentItem:
        directory = self.attachments_dir
        _ensure_attachments_dir(directory)
        existing_ids = {item.id for item in current.items}
        existing_stored = {item.stored_name for item in current.items}
        for attempt in range(16):
            candidate = uuid.uuid4().hex if attempt == 0 else os.urandom(16).hex()
            candidate_stored = stored_name(candidate, display_name)
            if (
                candidate in existing_ids
                or candidate_stored in existing_stored
                or os.path.lexists(directory / candidate_stored)
            ):
                continue
            break
        else:
            raise DocumentCapacityError("Could not choose an attachment file name")
        target = directory / candidate_stored
        temp_path = directory / f".attachment.{os.urandom(16).hex()}.tmp"
        temp_fd = os.open(
            temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
        )
        temp_exists = True
        placed = False
        try:
            os.fchmod(temp_fd, 0o600)
            digest = hashlib.sha256()
            total = 0
            with os.fdopen(temp_fd, "wb", closefd=False) as handle:
                while True:
                    chunk = os.read(source_fd, COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > source_size:
                        raise AttachmentSourceChangedError(MESSAGE_SOURCE_CHANGED)
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                full_fsync(temp_fd)
            after = os.fstat(source_fd)
            if total != source_size or after.st_size != source_size:
                raise AttachmentSourceChangedError(MESSAGE_SOURCE_CHANGED)
            sha256 = digest.hexdigest()
            if prefetched_hash is not None and sha256 != prefetched_hash:
                raise AttachmentSourceChangedError(MESSAGE_SOURCE_CHANGED)
            os.close(temp_fd)
            temp_fd = -1
            rename_noreplace(temp_path, target)
            temp_exists = False
            placed = True
            fsync_directory(directory)
            item = AttachmentItem(
                id=candidate,
                name=display_name,
                stored_name=candidate_stored,
                bytes=total,
                sha256=sha256,
                added_at=now_utc(),
                available=True,
            )
            self._write_manifest(current.revision + 1, (*current.items, item))
            return item
        except BaseException:
            if temp_fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(temp_fd)
            if temp_exists:
                with contextlib.suppress(OSError):
                    os.unlink(temp_path)
            elif placed:
                with contextlib.suppress(OSError):
                    os.unlink(target)
            raise

    def _write_manifest(self, revision: int, items: tuple[AttachmentItem, ...]) -> None:
        payload = {
            "schema": SCHEMA,
            "revision": revision,
            "items": [item.to_manifest_dict() for item in items],
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2)
        encoded += "\n"
        if len(encoded.encode("utf-8")) > MAX_MANIFEST_BYTES:
            raise DocumentCapacityError("attachments manifest exceeds byte budget")
        atomic_write_text(ATTACHMENTS.at(self._session_dir), encoded, mode=0o600)
