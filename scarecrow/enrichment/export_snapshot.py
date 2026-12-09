"""Noncreating export evidence frozen under existing document authority."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass

from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentValidationError,
)
from scarecrow.session_layout import (
    ENRICHMENT,
    ENRICHMENT_CATALOG_SNAPSHOT,
    open_state_dir_fd,
)

from .catalog import CATALOG_FILENAME, _parse_catalog
from .codec import parse_enrichment_document
from .matching import is_exact_alias_span, project_reference
from .persistence import MAX_FROZEN_BYTES
from .sources import from_row
from .validation import (
    MAX_CATALOG_BYTES,
    MAX_SIDECAR_BYTES,
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    decode_json,
    is_exportable,
    read_regular_file,
    validate_catalog_snapshot,
)


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _hash(raw):
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def _catalog_identity(catalog):
    return (
        None
        if catalog is None
        else {
            "catalog_id": catalog.catalog_id,
            "revision": catalog.revision,
            "digest": catalog.digest,
        }
    )


@dataclass(frozen=True, slots=True)
class ExportReferences:
    """Exact serialized public rows and their content-free evidence identity."""

    rows_json: bytes
    identity_json: bytes

    @property
    def rows(self):
        """Return a detached copy of accepted public reference metadata."""
        return json.loads(self.rows_json)

    @property
    def identity(self):
        """Return the exact identity bound into artifact and receipt."""
        return json.loads(self.identity_json)


def freeze_export_references(store, session, snapshot):
    """Read once without creating a store, permit, sidecar or enrichment lock.

    The caller owns document authority. Unsafe or malformed files fail closed;
    absent/stale/unavailable evidence is explicit and never exposes a URL.
    """
    try:
        return _freeze(store, session, snapshot.to_dict())
    except EnrichmentCapacityError as exc:
        raise DocumentCapacityError(str(exc)) from exc
    except EnrichmentConflictError as exc:
        raise DocumentConflictError(str(exc)) from exc
    except (EnrichmentError, OSError, ValueError, TypeError, KeyError) as exc:
        raise DocumentValidationError("reference export evidence unavailable") from exc


def _read_optional(fd, name, maximum):
    try:
        return read_regular_file(fd, name, maximum)
    except FileNotFoundError:
        return None


def _freeze(store, session, value):
    identity = {
        "state": "absent",
        "sidecar_sha256": None,
        "frozen_catalog_sha256": None,
        "current_catalog_sha256": None,
        "catalog": None,
        "current_catalog": None,
        "skipped_entries": 0,
        "projection_digest": value["projection_digest"],
        "transcript_revision": value["revision"],
        "enrichment_revision": None,
    }
    rows = []
    fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        state_fd = open_state_dir_fd(fd)
        try:
            raw = _read_optional(
                state_fd,
                ENRICHMENT.name,  # layout-ok: name: state-dir fd
                MAX_SIDECAR_BYTES,
            )
            frozen_raw = None
            if raw is not None:
                document = parse_enrichment_document(raw)
                frozen_raw = _read_optional(
                    state_fd,
                    ENRICHMENT_CATALOG_SNAPSHOT.name,  # layout-ok: name: state-dir fd
                    MAX_FROZEN_BYTES,
                )
        finally:
            os.close(state_fd)
        if raw is None:
            return ExportReferences(_canonical(rows), _canonical(identity))
        identity["sidecar_sha256"] = _hash(raw)
        identity["enrichment_revision"] = document.revision
        identity["frozen_catalog_sha256"] = _hash(frozen_raw)
        if frozen_raw is None:
            identity["state"] = "unavailable"
            return ExportReferences(_canonical(rows), _canonical(identity))
        frozen = decode_json(frozen_raw, MAX_FROZEN_BYTES, "frozen catalog")
        directory = os.fstat(fd)
        if (
            not isinstance(frozen, dict)
            or frozen.keys()
            != {"schema", "recording_id", "directory_identity", "catalog"}
            or type(frozen["schema"]) is not int
            or frozen["schema"] != 1
            or frozen["recording_id"] != document.recording_id
            or frozen["directory_identity"] != [directory.st_dev, directory.st_ino]
        ):
            raise EnrichmentError("frozen catalog identity changed")
        catalog = _parse_catalog(_canonical(frozen["catalog"]))
        identity["catalog"] = _catalog_identity(catalog)
        getter = getattr(store, "enrichment_export_catalog", None)
        admitted = getter() if getter is not None else None
        if admitted is not None:
            validate_catalog_snapshot(admitted)
        root_fd = os.open(session.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            current_raw = _read_optional(root_fd, CATALOG_FILENAME, MAX_CATALOG_BYTES)
        finally:
            os.close(root_fd)
        identity["current_catalog_sha256"] = _hash(current_raw)
        current = _parse_catalog(current_raw) if current_raw is not None else None
        identity["current_catalog"] = _catalog_identity(current)
        if (
            document.transcript_digest != value["source_digest"]
            or document.transcript_revision != value["revision"]
            or document.catalog_id != catalog.catalog_id
            or document.catalog_revision != catalog.revision
            or document.catalog_digest != catalog.digest
        ):
            identity["state"] = "stale"
        elif (
            current is None
            or admitted is None
            or _catalog_identity(current) != _catalog_identity(admitted)
        ):
            identity["state"] = "unavailable"
        else:
            identity["state"] = "present" if document.complete else "incomplete"
            rows, identity["skipped_entries"] = _rows(document, catalog, current, value)
    finally:
        os.close(fd)
    return ExportReferences(_canonical(rows), _canonical(identity))


def _rows(document, catalog, current, value):
    originals = {row["entry_id"]: row for row in value["entries"]}
    effective = {row["entry_id"]: row for row in value["effective_transcript"]}
    oversized_sources = {
        entry_id
        for entry_id, row in originals.items()
        if row.get("entry_type") == "transcript"
        and not is_exportable(
            {**row, "text": effective.get(entry_id, {}).get("text", row["text"])}
        )
    }
    visible = {
        row["entry_id"]: row
        for row in value["effective_transcript"]
        if not any(
            row.get(flag) for flag in ("is_deleted", "is_hidden", "split_hidden")
        )
    }
    entries = {entry.entry_id: entry for entry in catalog.entries}
    rows = []
    for item in document.items:
        row = originals.get(item.source_id)
        if (
            row is None
            or item.source_id in oversized_sources
            or item.source_id not in visible
        ):
            continue
        source = from_row({**row, "text": visible[item.source_id]["text"]})
        entry = entries.get(item.catalog_entry_id)
        if (
            entry is None
            or item.display_name != entry.display_name
            or item.metadata != entry.metadata
            or item.url != entry.url
            or item.timestamp != source.timestamp
            or not is_exact_alias_span(
                source.original_text, item.span.start, item.span.end, entry.aliases
            )
        ):
            raise EnrichmentError("reference metadata differs from frozen evidence")
        projected = project_reference(item, source, current)
        if not projected.exportable:
            continue
        rows.append(
            {
                "reference_id": item.reference_id,
                "recording_id": item.recording_id,
                "source_id": item.source_id,
                "source_digest": item.source_digest,
                "span": {
                    "entry_id": item.span.entry_id,
                    "start": item.span.start,
                    "end": item.span.end,
                },
                "surface": item.surface,
                "timestamp": item.timestamp,
                "elapsed": visible[item.source_id].get("elapsed"),
                "catalog_id": item.catalog_id,
                "catalog_revision": item.catalog_revision,
                "catalog_entry_id": item.catalog_entry_id,
                "display_name": item.display_name,
                "metadata": dict(item.metadata),
                "url": item.url,
                "decision_revision": item.decision_revision,
                "mapping_status": projected.mapping_status,
                "effective_start": projected.effective_start,
                "effective_end": projected.effective_end,
            }
        )
    return rows, len(oversized_sources)
