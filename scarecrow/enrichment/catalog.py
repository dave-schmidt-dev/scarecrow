"""Bounded local catalog lifecycle with stable entry IDs and atomic revisions."""

from __future__ import annotations

import json
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .models import CatalogEntry, CatalogSnapshot
from .validation import (
    MAX_CATALOG_BYTES,
    EnrichmentConflictError,
    EnrichmentError,
    atomic_publish,
    decode_json,
    read_regular_file,
    validate_catalog_entry,
    validate_catalog_snapshot,
    validate_identifier,
)

CATALOG_FILENAME = "enrichment_catalog.json"
CATALOG_LOCK_FILENAME = ".enrichment_catalog.lock"


@contextmanager
def exclusive_file_lock(directory_fd: int, name: str, timeout: float = 10.0):
    """Hold a bounded exclusive lock for one catalog or sidecar writer."""
    import fcntl

    try:
        fd = os.open(
            name,
            os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
    except FileExistsError:
        fd = os.open(name, os.O_RDWR | os.O_NOFOLLOW, dir_fd=directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise EnrichmentError("lock file must be regular")
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise EnrichmentConflictError(
                        "timed out waiting for enrichment lock"
                    ) from exc
                time.sleep(0.025)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True, slots=True)
class CatalogLoadResult:
    """Explicit result for absent, valid or invalid catalog state."""

    status: str
    snapshot: CatalogSnapshot | None = None
    error: str | None = None


def _payload(snapshot: CatalogSnapshot) -> dict[str, object]:
    """Build the canonical strict catalog wire representation."""
    return {
        "schema": 1,
        "catalog_id": snapshot.catalog_id,
        "revision": snapshot.revision,
        "entries": [
            {
                "entry_id": entry.entry_id,
                "display_name": entry.display_name,
                "aliases": list(entry.aliases),
                "metadata": dict(entry.metadata),
                "url": entry.url,
            }
            for entry in sorted(snapshot.entries, key=lambda row: row.entry_id)
        ],
        "digest": snapshot.digest,
    }


def _parse_catalog(raw: bytes) -> CatalogSnapshot:
    """Parse one known catalog schema and verify its content digest."""
    value = decode_json(raw, MAX_CATALOG_BYTES, "catalog")
    required = {"schema", "catalog_id", "revision", "entries", "digest"}
    if not isinstance(value, dict) or value.keys() not in (
        required,
        required | {"receipts"},
    ):
        raise EnrichmentError("unknown catalog schema")
    if type(value["schema"]) is not int or value["schema"] != 1:
        raise EnrichmentError("unknown catalog schema")
    if type(value["revision"]) is not int or not isinstance(value["entries"], list):
        raise EnrichmentError("invalid catalog envelope")
    if "receipts" in value:
        from .configuration import validate_receipts

        validate_receipts(value["receipts"])
        if any(r["revision"] > value["revision"] for r in value["receipts"]):
            raise EnrichmentError("catalog receipt revision changed")
    entries: list[CatalogEntry] = []
    for row in value["entries"]:
        if not isinstance(row, dict) or row.keys() != {
            "entry_id",
            "display_name",
            "aliases",
            "metadata",
            "url",
        }:
            raise EnrichmentError("invalid catalog entry schema")
        if (
            not isinstance(row["aliases"], list)
            or not isinstance(row["metadata"], dict)
            or any(
                not isinstance(key, str) or not isinstance(item, str)
                for key, item in row["metadata"].items()
            )
        ):
            raise EnrichmentError("invalid catalog entry data")
        entry = CatalogEntry(
            entry_id=row["entry_id"],
            display_name=row["display_name"],
            aliases=tuple(row["aliases"]),
            metadata=tuple(row["metadata"].items()),
            url=row["url"],
        )
        validate_catalog_entry(entry)
        entries.append(entry)
    snapshot = CatalogSnapshot(
        catalog_id=value["catalog_id"],
        revision=value["revision"],
        entries=tuple(entries),
    )
    validate_catalog_snapshot(snapshot)
    if value["digest"] != snapshot.digest:
        raise EnrichmentError("catalog digest mismatch")
    return snapshot


class CatalogStore:
    """Read and revise one catalog file in an existing local directory."""

    def __init__(self, directory: Path | str) -> None:
        """Bind the store to a nonsymlink directory and fixed catalog filename."""
        supplied = Path(directory).expanduser()
        if supplied.is_symlink():
            raise EnrichmentError("catalog directory must not be a symlink")
        self.directory = supplied.resolve(strict=True)
        if not self.directory.is_dir():
            raise EnrichmentError("catalog location must be a directory")
        self._directory_identity: tuple[int, int] | None = None
        fd = self._open_directory()
        try:
            info = os.fstat(fd)
            self._directory_identity = (info.st_dev, info.st_ino)
        finally:
            os.close(fd)

    def _open_directory(self) -> int:
        """Open the pinned catalog directory without following its final link."""
        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as exc:
            raise EnrichmentError("catalog directory is unavailable") from exc
        info = os.fstat(fd)
        if (
            self._directory_identity is not None
            and (
                info.st_dev,
                info.st_ino,
            )
            != self._directory_identity
        ):
            os.close(fd)
            raise EnrichmentConflictError("catalog directory identity changed")
        return fd

    def load(self) -> CatalogLoadResult:
        """Return the current bounded catalog state without hiding corruption."""
        fd = self._open_directory()
        try:
            try:
                raw = read_regular_file(fd, CATALOG_FILENAME, MAX_CATALOG_BYTES)
            except FileNotFoundError:
                return CatalogLoadResult("absent")
            except EnrichmentError as exc:
                return CatalogLoadResult("invalid", error=str(exc))
            try:
                return CatalogLoadResult("valid", _parse_catalog(raw))
            except EnrichmentError as exc:
                return CatalogLoadResult("invalid", error=str(exc))
        finally:
            os.close(fd)

    def initialize(
        self, catalog_id: str, entries: tuple[CatalogEntry, ...] = ()
    ) -> CatalogSnapshot:
        """Create revision one, failing closed if any file already exists."""
        validate_identifier(catalog_id, "catalog ID")
        return self._save(catalog_id, entries, expected_revision=None)

    def upsert(self, entry: CatalogEntry, expected_revision: int) -> CatalogSnapshot:
        """Add or rename one stable entry under an expected catalog revision."""
        validate_catalog_entry(entry)
        fd = self._open_directory()
        try:
            with exclusive_file_lock(fd, CATALOG_LOCK_FILENAME):
                current = self._current_locked(fd)
                if current.revision != expected_revision:
                    raise EnrichmentConflictError("catalog revision changed")
                entries = {row.entry_id: row for row in current.entries}
                entries[entry.entry_id] = entry
                return self._publish_locked(
                    fd, current.catalog_id, tuple(entries.values()), expected_revision
                )
        finally:
            os.close(fd)

    def remove(self, entry_id: str, expected_revision: int) -> CatalogSnapshot:
        """Remove one stable ID so future snapshots cannot produce matches."""
        validate_identifier(entry_id, "catalog entry ID")
        fd = self._open_directory()
        try:
            with exclusive_file_lock(fd, CATALOG_LOCK_FILENAME):
                current = self._current_locked(fd)
                if (
                    current.revision != expected_revision
                    or entry_id not in current.entry_ids
                ):
                    raise EnrichmentConflictError("catalog revision or entry changed")
                entries = tuple(
                    row for row in current.entries if row.entry_id != entry_id
                )
                return self._publish_locked(
                    fd, current.catalog_id, entries, expected_revision
                )
        finally:
            os.close(fd)

    def _save(
        self,
        catalog_id: str,
        entries: tuple[CatalogEntry, ...],
        expected_revision: int | None,
    ) -> CatalogSnapshot:
        fd = self._open_directory()
        try:
            with exclusive_file_lock(fd, CATALOG_LOCK_FILENAME):
                if expected_revision is None:
                    loaded = self.load()
                    if loaded.status != "absent":
                        raise EnrichmentConflictError(
                            "catalog already exists or is invalid"
                        )
                return self._publish_locked(fd, catalog_id, entries, expected_revision)
        finally:
            os.close(fd)

    def _current_locked(self, directory_fd: int) -> CatalogSnapshot:
        """Read and validate the current snapshot while holding its writer lock."""
        try:
            return _parse_catalog(
                read_regular_file(directory_fd, CATALOG_FILENAME, MAX_CATALOG_BYTES)
            )
        except FileNotFoundError as exc:
            raise EnrichmentConflictError("catalog is absent") from exc

    def _publish_locked(
        self,
        directory_fd: int,
        catalog_id: str,
        entries: tuple[CatalogEntry, ...],
        expected_revision: int | None,
    ) -> CatalogSnapshot:
        """Validate expected revision then atomically publish one full catalog."""
        if expected_revision is None:
            revision = 1
        else:
            current = self._current_locked(directory_fd)
            if (
                current.revision != expected_revision
                or current.catalog_id != catalog_id
            ):
                raise EnrichmentConflictError("catalog revision changed")
            revision = current.revision + 1
        snapshot = CatalogSnapshot(catalog_id, revision, tuple(entries))
        validate_catalog_snapshot(snapshot)
        payload = _payload(snapshot)
        if expected_revision is not None:
            prior = decode_json(
                read_regular_file(directory_fd, CATALOG_FILENAME, MAX_CATALOG_BYTES),
                MAX_CATALOG_BYTES,
                "catalog",
            )
            if "receipts" in prior:
                payload["receipts"] = prior["receipts"]
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        atomic_publish(directory_fd, CATALOG_FILENAME, raw, MAX_CATALOG_BYTES)
        return snapshot
