"""Finite limits and strict, no-follow validation for enrichment files."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from urllib.parse import urlsplit

from scarecrow.recording_document import MAX_ENTRY_TEXT_BYTES

from .models import EnrichmentDocument, SourceEntry, catalog_digest

MAX_CATALOG_RECORDS = 500
MAX_ALIASES_PER_RECORD = 8
MAX_ALIAS_CODEPOINTS = 128
MAX_TOTAL_ALIASES = 1000
MAX_CATALOG_BYTES = 256 * 1024
MAX_CATALOG_ENTRY_BYTES = 96 * 1024
MAX_SIDECAR_BYTES = 2 * 1024 * 1024
MAX_ITEMS = 1000
MAX_DECISION_HISTORY = 1000
MAX_LINES_PER_TICK = 100
MAX_PROPOSALS_PER_TICK = 1000
MAX_DECISION_COMMAND_ID = 128
MAX_STABLE_ID_CODEPOINTS = 128
MAX_DISPLAY_NAME_BYTES = 512
MAX_METADATA_FIELDS = 32
MAX_METADATA_KEY_BYTES = 128
MAX_METADATA_VALUE_BYTES = 2048
MAX_URL_BYTES = 4096
MAX_TIMESTAMP_BYTES = 256
SIDECAR_ITEM_KEYS = frozenset(
    {
        "reference_id",
        "recording_id",
        "source_id",
        "source_digest",
        "span",
        "surface",
        "catalog_id",
        "catalog_revision",
        "catalog_entry_id",
        "display_name",
        "metadata",
        "url",
        "timestamp",
        "state",
        "decision_revision",
    }
)
SIDECAR_EVENT_KEYS = frozenset(
    {
        "command_id",
        "request_digest",
        "reference_id",
        "kind",
        "requested_state",
        "previous_state",
        "result_state",
        "decision_revision",
        "document_revision",
    }
)

_IDENTIFIER = re.compile(
    rf"[A-Za-z0-9][A-Za-z0-9._:-]{{0,{MAX_STABLE_ID_CODEPOINTS - 1}}}\Z"
)
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")


class EnrichmentError(ValueError):
    """Base exception for validation, capacity and revision conflicts."""


class EnrichmentConflictError(EnrichmentError):
    """The requested recording, catalog or revision identity is stale."""


class EnrichmentTranscriptChangedError(EnrichmentConflictError):
    """The transcript changed since the client's read (normal while recording)."""


class EnrichmentCapacityError(EnrichmentError):
    """A documented file, item or work limit would be exceeded."""


def is_exportable(source: SourceEntry | Mapping) -> bool:
    """Whether a source fits the recording document's bounded text budget."""
    if isinstance(source, Mapping):
        texts = (source.get("original_text"), source.get("text"))
    else:
        texts = (source.original_text, source.effective_text)
    for text in texts:
        if not isinstance(text, str):
            continue
        try:
            if len(text.encode("utf-8")) > MAX_ENTRY_TEXT_BYTES:
                return False
        except UnicodeEncodeError:
            return False
    return True


def validate_identifier(value: object, label: str) -> str:
    """Validate a bounded stable ID without coercion."""
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise EnrichmentError(f"invalid {label}")
    return value


def validate_digest(value: object, label: str = "digest") -> str:
    """Validate a lowercase SHA-256 hexadecimal digest."""
    if not isinstance(value, str) or not _SHA256.fullmatch(value):
        raise EnrichmentError(f"invalid {label}")
    return value


def validate_text(value: object, label: str, maximum: int) -> str:
    """Validate UTF-8 text against a finite encoded-byte budget."""
    if not isinstance(value, str) or not value or "\0" in value:
        raise EnrichmentError(f"invalid {label}")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EnrichmentError(f"invalid {label} encoding") from exc
    if len(encoded) > maximum:
        raise EnrichmentCapacityError(f"{label} exceeds byte limit")
    return value


def validate_https_url(value: object) -> str | None:
    """Validate an optional owner-entered HTTPS URL and preserve it exactly."""
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise EnrichmentError("invalid HTTPS URL")
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise EnrichmentError("invalid HTTPS URL encoding") from exc
    if len(encoded) > MAX_URL_BYTES or any(
        ord(char) < 0x20 or char.isspace() for char in value
    ):
        raise EnrichmentError("invalid HTTPS URL")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise EnrichmentError("invalid HTTPS URL") from exc
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise EnrichmentError("invalid HTTPS URL")
    return value


def decode_json(raw: bytes, maximum: int, label: str) -> object:
    """Decode bounded UTF-8 JSON, rejecting duplicate keys and NaN values."""
    if len(raw) > maximum:
        raise EnrichmentCapacityError(f"{label} exceeds byte limit")

    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise EnrichmentError(f"duplicate {label} key")
            result[key] = value
        return result

    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_pairs,
            parse_constant=lambda value: (_ for _ in ()).throw(
                EnrichmentError(f"invalid {label} number: {value}")
            ),
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EnrichmentError(f"invalid {label} JSON") from exc


def read_regular_file(directory_fd: int, name: str, maximum: int) -> bytes:
    """Read one bounded regular file relative to a pinned directory descriptor."""
    if not name or "/" in name or name in (".", ".."):
        raise EnrichmentError("file name must be one component")
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd
        )
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise EnrichmentError("invalid regular enrichment file") from exc
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise EnrichmentError("enrichment file must be regular")
        if before.st_size > maximum:
            raise EnrichmentCapacityError("enrichment file exceeds byte limit")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(maximum + 1)
        after = os.fstat(fd)
        if len(raw) > maximum:
            raise EnrichmentCapacityError("enrichment file grew beyond byte limit")
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_size,
            after.st_mtime_ns,
        ):
            raise EnrichmentConflictError("enrichment file changed while reading")
        return raw
    finally:
        os.close(fd)


def validate_catalog_entry(entry) -> None:
    """Validate catalog entry fields and finite alias/metadata limits."""
    validate_identifier(entry.entry_id, "catalog entry ID")
    validate_text(entry.display_name, "catalog display name", MAX_DISPLAY_NAME_BYTES)
    if (
        not isinstance(entry.aliases, tuple)
        or not 1 <= len(entry.aliases) <= MAX_ALIASES_PER_RECORD
    ):
        raise EnrichmentError("catalog entry needs one to eight aliases")
    for alias in entry.aliases:
        validate_text(alias, "catalog alias", MAX_ALIAS_CODEPOINTS * 4)
        if len(alias) > MAX_ALIAS_CODEPOINTS:
            raise EnrichmentCapacityError("catalog alias exceeds codepoint limit")
    if len({alias.casefold() for alias in entry.aliases}) != len(entry.aliases):
        raise EnrichmentError("duplicate case-normalized alias in catalog entry")
    if (
        not isinstance(entry.metadata, tuple)
        or len(entry.metadata) > MAX_METADATA_FIELDS
    ):
        raise EnrichmentError("invalid catalog metadata")
    if len({key for key, _ in entry.metadata}) != len(entry.metadata):
        raise EnrichmentError("duplicate catalog metadata key")
    for key, value in entry.metadata:
        validate_text(key, "metadata key", MAX_METADATA_KEY_BYTES)
        validate_text(value, "metadata value", MAX_METADATA_VALUE_BYTES)
    validate_https_url(entry.url)
    encoded = json.dumps(
        {
            "display_name": entry.display_name,
            "aliases": entry.aliases,
            "metadata": dict(entry.metadata),
            "url": entry.url,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(encoded) > MAX_CATALOG_ENTRY_BYTES:
        raise EnrichmentCapacityError("catalog entry bytes exceed limit")


def validate_catalog_snapshot(snapshot) -> None:
    """Validate aggregate catalog limits before freezing or publishing it."""
    validate_identifier(snapshot.catalog_id, "catalog ID")
    if type(snapshot.revision) is not int or snapshot.revision < 1:
        raise EnrichmentError("invalid catalog revision")
    if (
        not isinstance(snapshot.entries, tuple)
        or len(snapshot.entries) > MAX_CATALOG_RECORDS
    ):
        raise EnrichmentCapacityError("catalog record count exceeds limit")
    aliases = 0
    for entry in snapshot.entries:
        validate_catalog_entry(entry)
        aliases += len(entry.aliases)
    if len({entry.entry_id for entry in snapshot.entries}) != len(snapshot.entries):
        raise EnrichmentError("duplicate catalog entry ID")
    if aliases > MAX_TOTAL_ALIASES:
        raise EnrichmentCapacityError("catalog alias count exceeds limit")
    validate_digest(snapshot.digest, "catalog digest")
    if snapshot.digest != catalog_digest(
        snapshot.catalog_id, snapshot.revision, snapshot.entries
    ):
        raise EnrichmentError("catalog snapshot digest mismatch")
    from .catalog import _payload

    if (
        len(
            json.dumps(
                _payload(snapshot), ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
        )
        > MAX_CATALOG_BYTES
    ):
        raise EnrichmentCapacityError("catalog bytes exceed limit")


def validate_source_text(source) -> None:
    """Validate source text, immutable identity and half-open original spans."""
    validate_identifier(source.source_id, "source ID")
    validate_digest(source.source_digest, "source digest")
    for label, value in (
        ("original source text", source.original_text),
        ("effective source text", source.effective_text),
    ):
        if not isinstance(value, str) or "\0" in value:
            raise EnrichmentError(f"invalid {label}")
        try:
            size = len(value.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise EnrichmentError(f"invalid {label} encoding") from exc
        if size > MAX_ENTRY_TEXT_BYTES:
            raise EnrichmentCapacityError(f"{label} exceeds byte limit")
    if source.timestamp is not None:
        validate_text(source.timestamp, "source timestamp", MAX_TIMESTAMP_BYTES)


def atomic_publish(
    directory_fd: int, name: str, raw: bytes, maximum: int, *, publish=None
) -> None:
    """Atomically publish bounded bytes into a pinned directory."""
    from scarecrow.atomic_io import atomic_write_bytes

    if len(raw) > maximum:
        raise EnrichmentCapacityError("enrichment result exceeds byte limit")
    try:
        existing = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
        existing = None
    if existing is not None and not stat.S_ISREG(existing.st_mode):
        raise EnrichmentError("enrichment target must be a regular file")
    atomic_write_bytes(name, raw, mode=0o600, dir_fd=directory_fd, publish=publish)


def parse_enrichment_document(raw: bytes) -> EnrichmentDocument:
    """Decode the bounded sidecar through its cohesive schema codec."""
    from .codec import parse_enrichment_document as parse

    return parse(raw)
