"""Pure per-recording enrichment settings with explicit capture freezing."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from typing import Literal

from .models import CatalogSnapshot

EnrichmentMode = Literal["off", "local_catalog"]


@dataclass(frozen=True, slots=True)
class EnrichmentSettings:
    """Owner setting; construction has no environment or global config reads."""

    mode: EnrichmentMode = "off"

    def __post_init__(self) -> None:
        """Reject unknown modes instead of silently enabling a default."""
        if self.mode not in ("off", "local_catalog"):
            raise ValueError("mode must be 'off' or 'local_catalog'")


@dataclass(frozen=True, slots=True)
class FrozenEnrichmentSettings:
    """Settings and catalog identity captured together at recording start."""

    mode: EnrichmentMode
    catalog: CatalogSnapshot | None


def freeze_settings(
    settings: EnrichmentSettings, catalog: CatalogSnapshot | None
) -> FrozenEnrichmentSettings:
    """Freeze settings and require a catalog snapshot only when enabled."""
    if settings.mode == "local_catalog" and catalog is None:
        raise ValueError("local catalog mode requires an immutable snapshot")
    return FrozenEnrichmentSettings(
        mode=settings.mode,
        catalog=catalog if settings.mode == "local_catalog" else None,
    )


class SettingsStore:
    """One revisioned backend preference, with atomic durable command receipts."""

    filename = "enrichment_settings.json"
    lockname = ".enrichment_settings.lock"

    def __init__(self, directory):
        self.directory = directory
        self.directory_identity = None

    def _open_directory(self):
        import os

        from .validation import EnrichmentConflictError

        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError as exc:
            if self.directory_identity is not None:
                raise EnrichmentConflictError(
                    "recording library is unavailable"
                ) from exc
            raise
        info = os.fstat(fd)
        identity = (info.st_dev, info.st_ino)
        if self.directory_identity is not None and identity != self.directory_identity:
            os.close(fd)
            raise EnrichmentConflictError("recording library identity changed")
        self.directory_identity = identity
        return fd

    @contextmanager
    def publication(self, fd):
        import os

        from .validation import EnrichmentConflictError

        current = self._open_directory()
        try:
            a, b = os.fstat(fd), os.fstat(current)
            if (a.st_dev, a.st_ino) != (b.st_dev, b.st_ino):
                raise EnrichmentConflictError("recording library identity changed")
            yield
        finally:
            os.close(current)

    def read(self):
        import os

        from .configuration import MAX_SETTINGS_BYTES, parse_settings
        from .validation import read_regular_file

        try:
            fd = self._open_directory()
        except FileNotFoundError:
            return {"schema": 1, "revision": 0, "mode": "off", "receipts": []}
        try:
            try:
                raw = read_regular_file(fd, self.filename, MAX_SETTINGS_BYTES)
            except FileNotFoundError:
                return {"schema": 1, "revision": 0, "mode": "off", "receipts": []}
            return parse_settings(raw)
        finally:
            os.close(fd)

    def update(self, mode, expected_revision, command_id, *, before_publish=None):
        import os

        from .catalog import exclusive_file_lock
        from .configuration import (
            MAX_SETTINGS_BYTES,
            command_receipt,
            encode,
            request_digest,
        )
        from .validation import EnrichmentConflictError, atomic_publish

        EnrichmentSettings(mode)
        if type(expected_revision) is not int or expected_revision < 0:
            raise EnrichmentConflictError("expected settings revision is invalid")
        intent = {
            "action": "settings_update",
            "mode": mode,
            "expected_revision": expected_revision,
        }
        digest = request_digest(intent)
        fd = self._open_directory()
        try:
            with exclusive_file_lock(fd, self.lockname):
                current = self.read()
                receipt = command_receipt(current["receipts"], command_id, digest)
                if receipt is not None:
                    return current, receipt
                if current["revision"] != expected_revision:
                    raise EnrichmentConflictError("settings revision changed")
                if before_publish is not None:
                    before_publish()
                receipt = {
                    "command_id": command_id,
                    "request_digest": digest,
                    "action": "settings_update",
                    "revision": expected_revision + 1,
                }
                updated = {
                    "schema": 1,
                    "revision": expected_revision + 1,
                    "mode": mode,
                    "receipts": [*current["receipts"], receipt],
                }
                atomic_publish(
                    fd,
                    self.filename,
                    encode(updated),
                    MAX_SETTINGS_BYTES,
                    publish=lambda: self.publication(fd),
                )
                return updated, receipt
        finally:
            os.close(fd)
