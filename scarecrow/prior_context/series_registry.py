"""Versioned storage and process-safe mutations for recording series."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from scarecrow.atomic_io import atomic_write_bytes

from .identity import is_recording_key

FILENAME = "recording_series.json"
LOCK_FILENAME = FILENAME + ".lock"
SCHEMA = 1
MAX_BYTES = 256 * 1024
MAX_SERIES = 64
MAX_MEMBERS = 1024
MAX_NAME_CHARS = 80
MAX_ADDRESS_CHARS = 255
_SERIES_ID = re.compile(r"^[0-9a-f]{32}$")
_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


class SeriesStoreError(ValueError):
    """A registry read, validation or revision-checked write failed."""


@dataclass(frozen=True)
class Member:
    """One stable recording identity and its current directory hint."""

    key: str
    address: str
    date: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "recording_key": self.key,
            "address_hint": self.address,
            "date_hint": self.date,
        }


@dataclass(frozen=True)
class Series:
    """An explicitly named set of recordings."""

    series_id: str
    name: str
    enabled: bool
    members: tuple[Member, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "series_id": self.series_id,
            "name": self.name,
            "enabled": self.enabled,
            "members": [member.to_dict() for member in self.members],
        }


@dataclass(frozen=True)
class Registry:
    """Schema-1 registry or a visible non-writable read state."""

    status: str
    revision: int = 0
    default_series_id: str | None = None
    series: tuple[Series, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": SCHEMA,
            "revision": self.revision,
            "default_series_id": self.default_series_id,
            "series": [item.to_dict() for item in self.series],
        }

    def get(self, series_id: str) -> Series | None:
        return next((item for item in self.series if item.series_id == series_id), None)


def valid_series_id(value: object) -> bool:
    """Return whether *value* is a canonical random 128-bit series ID."""
    return isinstance(value, str) and _SERIES_ID.fullmatch(value) is not None


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.absolute())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


@contextlib.contextmanager
def registry_lock(root: Path) -> Iterator[None]:
    """Serialize registry read-modify-write cycles across threads and processes."""
    root = Path(root)
    if not root.is_dir():
        raise SeriesStoreError("library_unavailable")
    lock_path = root / LOCK_FILENAME
    with _lock_for(lock_path):
        fd = os.open(
            lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
        )
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _address(value: object) -> str | None:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_ADDRESS_CHARS
        or value.startswith(".")
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\0" in value
        or any(not ch.isprintable() for ch in value)
    ):
        return None
    return value


def parse_member(raw: object) -> Member | None:
    """Parse a strict registry member row."""
    if not isinstance(raw, dict) or set(raw) != {
        "recording_key",
        "address_hint",
        "date_hint",
    }:
        return None
    key = raw.get("recording_key")
    address, day = _address(raw.get("address_hint")), raw.get("date_hint")
    if (
        not is_recording_key(key)
        or address is None
        or not isinstance(day, str)
        or len(day) > 40
    ):
        return None
    return Member(key, address, day)


def _parse_registry(raw: object) -> Registry | None:
    if not isinstance(raw, dict) or set(raw) != {
        "schema",
        "revision",
        "default_series_id",
        "series",
    }:
        return None
    revision, default_id, rows = (
        raw.get("revision"),
        raw.get("default_series_id"),
        raw.get("series"),
    )
    if (
        type(raw.get("schema")) is not int
        or raw["schema"] != SCHEMA
        or type(revision) is not int
        or revision < 0
        or (default_id is not None and not valid_series_id(default_id))
        or not isinstance(rows, list)
        or len(rows) > MAX_SERIES
    ):
        return None
    parsed, seen_ids = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {
            "series_id",
            "name",
            "enabled",
            "members",
        }:
            return None
        series_id, name, enabled, members = (
            row.get("series_id"),
            row.get("name"),
            row.get("enabled"),
            row.get("members"),
        )
        if (
            not valid_series_id(series_id)
            or series_id in seen_ids
            or not isinstance(name, str)
            or not name.strip()
            or len(name) > MAX_NAME_CHARS
            or any(not ch.isprintable() for ch in name)
            or type(enabled) is not bool
            or not isinstance(members, list)
            or len(members) > MAX_MEMBERS
        ):
            return None
        seen_ids.add(series_id)
        parsed_members, seen_keys = [], set()
        for item in members:
            member = parse_member(item)
            if member is None or member.key in seen_keys:
                return None
            seen_keys.add(member.key)
            parsed_members.append(member)
        parsed.append(Series(series_id, name.strip(), enabled, tuple(parsed_members)))
    if default_id is not None:
        default = next((item for item in parsed if item.series_id == default_id), None)
        if default is None or not default.enabled:
            return None
    return Registry("ok", revision, default_id, tuple(parsed))


def _read_registry(root: Path) -> Registry:
    path = Path(root) / FILENAME
    try:
        if path.is_symlink():
            return Registry("corrupt")
        if not path.exists():
            return Registry("absent")
        with path.open("rb") as handle:
            data = handle.read(MAX_BYTES + 1)
    except OSError:
        return Registry("corrupt")
    if len(data) > MAX_BYTES:
        return Registry("corrupt")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        return Registry("corrupt")
    if isinstance(value, dict) and "schema" in value:
        schema = value.get("schema")
        if type(schema) is int and schema != SCHEMA:
            return Registry("unknown_schema")
        if type(schema) is not int:
            return Registry("corrupt")
    result = _parse_registry(value)
    return result if result is not None else Registry("corrupt")


def read_registry(root: Path | str) -> Registry:
    """Read the registry without creating it; corruption remains distinguishable."""
    return _read_registry(Path(root))


def write_registry(root: Path, registry: Registry) -> Registry:
    """Durably publish one complete registry while the caller holds its lock."""
    data = (
        json.dumps(
            registry.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        + "\n"
    ).encode()
    if len(data) > MAX_BYTES:
        raise SeriesStoreError("capacity")
    parsed = _parse_registry(registry.to_dict())
    if parsed is None:
        raise SeriesStoreError("invalid_registry")
    atomic_write_bytes(Path(root) / FILENAME, data, mode=0o600)
    return parsed


def current_for_write(root: Path) -> Registry:
    """Return the current writable schema, refusing corruption and unknown versions."""
    current = _read_registry(root)
    if current.status in {"unknown_schema", "corrupt"}:
        raise SeriesStoreError(current.status)
    return current if current.status == "ok" else Registry("ok")


def check_revision(current: Registry, expected_revision: object) -> None:
    """Require an exact integer compare-and-swap revision."""
    if type(expected_revision) is not int or expected_revision != current.revision:
        raise SeriesStoreError("revision_conflict")


def create_series(
    root: Path | str, name: object, expected_revision: object
) -> Registry:
    """Create an empty enabled series and make it the future default."""
    root = Path(root)
    if not isinstance(name, str):
        raise SeriesStoreError("invalid_name")
    name = " ".join(name.split())
    if (
        not name
        or len(name) > MAX_NAME_CHARS
        or any(not ch.isprintable() for ch in name)
    ):
        raise SeriesStoreError("invalid_name")
    with registry_lock(root):
        current = current_for_write(root)
        check_revision(current, expected_revision)
        if len(current.series) >= MAX_SERIES:
            raise SeriesStoreError("capacity")
        item = Series(uuid.uuid4().hex, name, True)
        return write_registry(
            root,
            Registry(
                "ok", current.revision + 1, item.series_id, (*current.series, item)
            ),
        )


def set_default(
    root: Path | str, series_id: object, expected_revision: object
) -> Registry:
    """Set or clear the next-Start default under the registry revision."""
    if series_id is not None and not valid_series_id(series_id):
        raise SeriesStoreError("invalid_series_id")
    root = Path(root)
    with registry_lock(root):
        current = current_for_write(root)
        check_revision(current, expected_revision)
        if series_id is not None:
            item = current.get(series_id)
            if item is None:
                raise SeriesStoreError("series_missing")
            if not item.enabled:
                raise SeriesStoreError("series_disabled")
        return write_registry(
            root, Registry("ok", current.revision + 1, series_id, current.series)
        )


def set_enabled(
    root: Path | str, series_id: object, enabled: object, expected_revision: object
) -> Registry:
    """Enable or disable future automatic inheritance for one series."""
    if not valid_series_id(series_id) or type(enabled) is not bool:
        raise SeriesStoreError("invalid_series_id")
    root = Path(root)
    with registry_lock(root):
        current = current_for_write(root)
        check_revision(current, expected_revision)
        if current.get(series_id) is None:
            raise SeriesStoreError("series_missing")
        rows = tuple(
            Series(
                item.series_id,
                item.name,
                enabled if item.series_id == series_id else item.enabled,
                item.members,
            )
            for item in current.series
        )
        default = (
            None
            if current.default_series_id == series_id and not enabled
            else current.default_series_id
        )
        return write_registry(root, Registry("ok", current.revision + 1, default, rows))
