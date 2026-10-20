"""Small bounded library configuration; Start consumes only its verified cache."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

from .catalog import (
    CATALOG_FILENAME,
    CATALOG_LOCK_FILENAME,
    CatalogStore,
    _payload,
    exclusive_file_lock,
)
from .settings import EnrichmentSettings, SettingsStore
from .validation import (
    MAX_CATALOG_BYTES,
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    atomic_publish,
    decode_json,
    read_regular_file,
    validate_catalog_entry,
    validate_digest,
    validate_identifier,
)

MAX_CONFIG_RECEIPTS = 1000
MAX_SETTINGS_BYTES = 256 * 1024
CONFIGURATION_ACTIONS = frozenset(
    {
        "settings_read",
        "settings_update",
        "catalog_read",
        "catalog_upsert",
        "catalog_remove",
    }
)


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def request_digest(intent):
    return hashlib.sha256(
        json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def validate_receipts(value):
    """Validate bounded receipts before accepting a persisted configuration."""
    if not isinstance(value, list) or len(value) > MAX_CONFIG_RECEIPTS:
        raise EnrichmentCapacityError("configuration receipt capacity exceeded")
    seen = set()
    for receipt in value:
        if (
            not isinstance(receipt, dict)
            or receipt.keys() != {"command_id", "request_digest", "action", "revision"}
            or receipt["action"]
            not in {
                "settings_update",
                "catalog_upsert",
                "catalog_remove",
                "catalog_initialize",
            }
            or type(receipt["revision"]) is not int
            or receipt["revision"] < 1
        ):
            raise EnrichmentError("invalid configuration receipt")
        key = validate_identifier(receipt["command_id"], "command ID")
        validate_digest(receipt["request_digest"], "request digest")
        if key in seen:
            raise EnrichmentError("duplicate configuration command ID")
        seen.add(key)
    return value


def command_receipt(receipts, command_id, digest):
    validate_identifier(command_id, "command ID")
    validate_receipts(receipts)
    prior = next((r for r in receipts if r["command_id"] == command_id), None)
    if prior is not None and prior["request_digest"] != digest:
        raise EnrichmentConflictError("configuration command ID reused")
    if prior is None and len(receipts) >= MAX_CONFIG_RECEIPTS:
        raise EnrichmentCapacityError("configuration receipt capacity exceeded")
    return prior


def parse_settings(raw):
    value = decode_json(raw, MAX_SETTINGS_BYTES, "enrichment settings")
    if (
        not isinstance(value, dict)
        or value.keys() != {"schema", "revision", "mode", "receipts"}
        or type(value["schema"]) is not int
        or value["schema"] != 1
        or type(value["revision"]) is not int
        or value["revision"] < 1
    ):
        raise EnrichmentError("invalid enrichment settings schema")
    EnrichmentSettings(value["mode"])
    validate_receipts(value["receipts"])
    if any(r["revision"] > value["revision"] for r in value["receipts"]):
        raise EnrichmentError("settings receipt revision changed")
    return value


class EnrichmentConfiguration:
    """Own settings/catalog file I/O outside the runtime's short cache lock."""

    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.settings = SettingsStore(self.directory)
        self.lock = threading.Lock()

    def read(self):
        """Read absent defaults without creating a directory, sidecar or lock."""
        settings_error = catalog_error = None
        try:
            settings = self.settings.read()
        except (OSError, EnrichmentError, ValueError) as exc:
            settings = {"schema": 1, "revision": 0, "mode": "off", "receipts": []}
            settings_error = str(exc)
        catalog = None
        catalog_status = "absent"
        if self.directory.exists() and settings_error is None:
            try:
                result = CatalogStore(self.directory).load()
                catalog, catalog_status, catalog_error = (
                    result.snapshot,
                    result.status,
                    result.error,
                )
            except (OSError, EnrichmentError) as exc:
                catalog_status, catalog_error = "invalid", str(exc)
        elif settings_error is not None:
            catalog_status, catalog_error = (
                "invalid",
                "recording library settings unavailable",
            )
        return settings, catalog, settings_error, catalog_status, catalog_error

    def summary(self, state=None):
        settings, catalog, error, status, catalog_error = state or self.read()
        return {
            "schema": 1,
            "library_id": str(self.directory),
            "settings_revision": settings["revision"],
            "mode": settings["mode"],
            "settings_status": "invalid" if error else "valid",
            "settings_error": error,
            "catalog_status": status,
            "catalog_error": catalog_error,
            "catalog_id": catalog.catalog_id if catalog else None,
            "catalog_revision": catalog.revision if catalog else 0,
            "catalog_digest": catalog.digest if catalog else None,
            "catalog_count": len(catalog.entries) if catalog else 0,
        }

    def ensure_directory(self):
        if self.settings.directory_identity is not None:
            fd = self.settings._open_directory()
            os.close(fd)
        else:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = self.settings._open_directory()
            os.close(fd)
        if self.directory.is_symlink() or not self.directory.is_dir():
            raise EnrichmentError("configuration directory is unavailable")

    def update_settings(self, mode, revision, command_id):
        with self.lock:
            self.ensure_directory()

            def ensure_catalog():
                loaded = CatalogStore(self.directory).load()
                if loaded.status == "invalid":
                    raise EnrichmentConflictError(
                        "catalog unavailable; settings unchanged"
                    )
                if loaded.status == "absent":
                    self._catalog_command(
                        "catalog_initialize", "init_" + request_digest(command_id), 0
                    )

            result = self.settings.update(
                mode,
                revision,
                command_id,
                before_publish=ensure_catalog if mode == "local_catalog" else None,
            )
            return result[1]

    def update_catalog(self, action, revision, command_id, entry=None, entry_id=None):
        with self.lock:
            self.ensure_directory()
            return self._catalog_command(action, command_id, revision, entry, entry_id)

    def _catalog_command(self, action, command_id, revision, entry=None, entry_id=None):
        """Publish the exact catalog revision and command receipt in one replace."""
        if entry is not None:
            validate_catalog_entry(entry)
        intent = {
            "action": action,
            "expected_revision": revision,
            "entry_id": entry_id,
            "entry": (
                {
                    "entry_id": entry.entry_id,
                    "display_name": entry.display_name,
                    "aliases": list(entry.aliases),
                    "metadata": [list(pair) for pair in entry.metadata],
                    "url": entry.url,
                }
                if entry
                else None
            ),
        }
        digest = request_digest(intent)
        store = CatalogStore(self.directory)
        fd = store._open_directory()
        try:
            with exclusive_file_lock(fd, CATALOG_LOCK_FILENAME):
                try:
                    raw = read_regular_file(fd, CATALOG_FILENAME, MAX_CATALOG_BYTES)
                except FileNotFoundError:
                    current = None
                    receipts = []
                else:
                    from .catalog import _parse_catalog

                    current = _parse_catalog(raw)
                    receipts = decode_json(raw, MAX_CATALOG_BYTES, "catalog").get(
                        "receipts", []
                    )
                prior = command_receipt(receipts, command_id, digest)
                if prior is not None:
                    return prior
                if (current.revision if current else 0) != revision:
                    raise EnrichmentConflictError("catalog revision changed")
                entries = {e.entry_id: e for e in current.entries} if current else {}
                if action == "catalog_upsert" and entry is not None:
                    entries[entry.entry_id] = entry
                elif action == "catalog_remove":
                    validate_identifier(entry_id, "entry ID")
                    if entry_id not in entries:
                        raise EnrichmentConflictError("catalog entry is unavailable")
                    del entries[entry_id]
                elif action != "catalog_initialize":
                    raise EnrichmentError("invalid catalog operation")
                from .models import CatalogSnapshot
                from .validation import validate_catalog_snapshot

                snapshot = CatalogSnapshot(
                    current.catalog_id if current else uuid.uuid4().hex,
                    revision + 1,
                    tuple(entries.values()),
                )
                validate_catalog_snapshot(snapshot)
                receipt = {
                    "command_id": command_id,
                    "request_digest": digest,
                    "action": action,
                    "revision": snapshot.revision,
                }
                payload = {**_payload(snapshot), "receipts": [*receipts, receipt]}
                atomic_publish(
                    fd,
                    CATALOG_FILENAME,
                    encode(payload),
                    MAX_CATALOG_BYTES,
                    publish=lambda: self.settings.publication(fd),
                )
                return receipt
        finally:
            os.close(fd)
