"""Manifest model, validation, and name rules for recording attachments.

The manifest schema is schema 1::

    {"schema": 1, "revision": N,
     "items": [{"id", "name", "stored_name", "bytes", "sha256", "added_at"}]}

Unknown schemas, malformed rows, symlinks, and oversized reads fail closed
with :class:`DocumentCorruptError`. Names are normalized for display and the
stored component is always a bounded single path component.
"""

from __future__ import annotations

import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentValidationError,
)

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
    "AttachmentTooLargeError",
    "AttachmentUnsupportedTypeError",
]

SCHEMA = 1
MAX_ATTACHMENTS = 50
MAX_ATTACHMENT_BYTES = 100 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_NAME_CHARS = 200
MAX_STORED_NAME_BYTES = 255
ALLOWED_EXTENSIONS = frozenset(
    [
        "pdf",
        "png",
        "jpg",
        "jpeg",
        "heic",
        "gif",
        "webp",
        "tiff",
        "txt",
        "md",
        "csv",
        "tsv",
        "json",
        "rtf",
        "doc",
        "docx",
        "xls",
        "xlsx",
        "ppt",
        "pptx",
        "key",
        "pages",
        "numbers",
        "odt",
        "ods",
        "odp",
        "eml",
        "ics",
    ]
)
MESSAGE_UNSUPPORTED_TYPE = "This file type can't be attached."
MESSAGE_TOO_LARGE = "Files over 100 MB can't be attached."
MESSAGE_TOO_MANY = "A recording can have at most 50 attachments."
MESSAGE_SOURCE_INVALID = "That file can't be attached."
MESSAGE_SOURCE_CHANGED = "The file changed while it was being attached. Try again."
MESSAGE_NOT_FOUND = "That attachment doesn't exist."
_MANIFEST_KEYS = frozenset({"schema", "revision", "items"})
_ITEM_KEYS = frozenset({"id", "name", "stored_name", "bytes", "sha256", "added_at"})
_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")


class AttachmentUnsupportedTypeError(DocumentValidationError):
    """The source file extension is not an allowed attachment type."""


class AttachmentInvalidSourceError(DocumentValidationError):
    """The source path is not an absolute regular non-symlink file."""


class AttachmentSourceChangedError(DocumentValidationError):
    """The source file's size changed while it was being copied."""


class AttachmentTooLargeError(DocumentCapacityError):
    """The source file exceeds the per-attachment byte limit."""


class AttachmentLimitError(DocumentCapacityError):
    """The recording already holds the maximum number of attachments."""


def reject_json_constant(value: str) -> None:
    """Reject non-standard JSON constants such as NaN and Infinity."""
    raise ValueError(f"invalid JSON constant: {value}")


def has_control(text: str) -> bool:
    """Return True when ``text`` contains a Unicode control character."""
    return any(unicodedata.category(char) == "Cc" for char in text)


@dataclass(frozen=True, slots=True)
class AttachmentItem:
    """One attached file row, with its current on-disk availability."""

    id: str
    name: str
    stored_name: str
    bytes: int
    sha256: str
    added_at: str
    available: bool = True

    def to_dict(self) -> dict[str, object]:
        """Return the bridge-facing row, without the content hash."""
        return {
            "id": self.id,
            "name": self.name,
            "stored_name": self.stored_name,
            "bytes": self.bytes,
            "added_at": self.added_at,
            "available": self.available,
        }

    def to_manifest_dict(self) -> dict[str, object]:
        """Return the persisted manifest row."""
        return {
            "id": self.id,
            "name": self.name,
            "stored_name": self.stored_name,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "added_at": self.added_at,
        }


@dataclass(frozen=True, slots=True)
class AttachmentDocument:
    """Canonical revisioned attachment manifest for one recording."""

    schema: int = SCHEMA
    revision: int = 0
    items: tuple[AttachmentItem, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))


def _validate_item(raw: object) -> AttachmentItem:
    if not isinstance(raw, dict) or set(raw) != _ITEM_KEYS:
        raise DocumentCorruptError("attachments manifest item is malformed")
    item_id, name, stored_name = raw["id"], raw["name"], raw["stored_name"]
    size, sha256, added_at = raw["bytes"], raw["sha256"], raw["added_at"]
    if type(item_id) is not str or _ID_RE.fullmatch(item_id) is None:
        raise DocumentCorruptError("attachments manifest item id is invalid")
    if (
        type(name) is not str
        or not name
        or len(name) > MAX_NAME_CHARS
        or "/" in name
        or "\\" in name
        or has_control(name)
    ):
        raise DocumentCorruptError("attachments manifest item name is invalid")
    if (
        type(stored_name) is not str
        or not stored_name
        or stored_name.startswith(".")
        or "/" in stored_name
        or "\\" in stored_name
        or has_control(stored_name)
        or len(stored_name.encode("utf-8")) > MAX_STORED_NAME_BYTES
    ):
        raise DocumentCorruptError("attachments manifest stored name is invalid")
    if type(size) is not int or not 0 <= size <= MAX_ATTACHMENT_BYTES:
        raise DocumentCorruptError("attachments manifest item size is invalid")
    if type(sha256) is not str or _SHA256_RE.fullmatch(sha256) is None:
        raise DocumentCorruptError("attachments manifest item hash is invalid")
    if type(added_at) is not str or not added_at or len(added_at) > 64:
        raise DocumentCorruptError("attachments manifest item timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(added_at.replace("Z", "+00:00"))
    except ValueError:
        raise DocumentCorruptError(
            "attachments manifest item timestamp is invalid"
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() != timedelta(0):
        raise DocumentCorruptError("attachments manifest item timestamp is not UTC")
    return AttachmentItem(item_id, name, stored_name, size, sha256, added_at)


def validate_manifest(data: object) -> AttachmentDocument:
    """Validate decoded manifest JSON or raise :class:`DocumentCorruptError`."""
    if not isinstance(data, dict):
        raise DocumentCorruptError("attachments manifest root must be an object")
    if set(data) - _MANIFEST_KEYS:
        raise DocumentCorruptError("attachments manifest has unknown fields")
    schema = data.get("schema")
    if type(schema) is not int:
        raise DocumentCorruptError("missing or invalid attachments schema")
    if schema != SCHEMA:
        raise DocumentCorruptError(f"unknown attachments schema: {schema}")
    revision = data.get("revision")
    if type(revision) is not int or revision < 0:
        raise DocumentCorruptError("invalid attachments revision")
    raw_items = data.get("items")
    if not isinstance(raw_items, list):
        raise DocumentCorruptError("attachments items must be a list")
    if len(raw_items) > MAX_ATTACHMENTS:
        raise DocumentCorruptError("attachments manifest exceeds item limit")
    items = [_validate_item(raw) for raw in raw_items]
    ids = [item.id for item in items]
    stored = [item.stored_name for item in items]
    if len(set(ids)) != len(ids):
        raise DocumentCorruptError("attachments manifest has duplicate ids")
    if len(set(stored)) != len(stored):
        raise DocumentCorruptError("attachments manifest has duplicate stored names")
    return AttachmentDocument(schema=SCHEMA, revision=revision, items=tuple(items))


def read_regular_bounded(path, max_bytes: int) -> bytes:
    """Read a bounded regular non-symlink file, refusing special files."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise DocumentCorruptError("attachments manifest is not a regular file")
        if info.st_size > max_bytes:
            raise DocumentCorruptError("attachments manifest exceeds size limit")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise DocumentCorruptError("attachments manifest exceeds size limit")
        return data
    finally:
        os.close(fd)


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Return the longest prefix of ``text`` within ``max_bytes`` UTF-8 bytes."""
    kept: list[str] = []
    used = 0
    for char in text:
        size = len(char.encode("utf-8"))
        if used + size > max_bytes:
            break
        kept.append(char)
        used += size
    return "".join(kept)


def sanitize_name(raw_name: str) -> str:
    """Normalize a display name: NFC, no separators or controls, bounded."""
    normalized = unicodedata.normalize("NFC", raw_name)
    cleaned = "".join(
        char
        for char in normalized
        if char not in ("/", "\\") and unicodedata.category(char) != "Cc"
    )
    if not cleaned.strip() or cleaned in (".", ".."):
        cleaned = "attachment"
    stem, extension = os.path.splitext(cleaned)
    return stem[: MAX_NAME_CHARS - len(extension)] + extension


def stored_name(attachment_id: str, name: str) -> str:
    """Return the bounded, prefixed, single-component stored file name."""
    prefix = f"{attachment_id[:8]}-"
    budget = MAX_STORED_NAME_BYTES - len(prefix.encode("utf-8"))
    # Keep the extension, so a very long name still opens in the right app.
    stem, extension = os.path.splitext(name)
    return prefix + truncate_utf8(stem, budget - len(extension.encode())) + extension


def allowed_extension(raw_name: str) -> bool:
    """Return True when the lower-cased final extension is allowlisted."""
    suffix = os.path.splitext(unicodedata.normalize("NFC", raw_name))[1]
    return len(suffix) > 1 and suffix[1:].lower() in ALLOWED_EXTENSIONS


def now_utc() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
