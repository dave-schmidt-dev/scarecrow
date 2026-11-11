"""Runtime-only frozen catalog retention and exact-source digest rebinding."""

from __future__ import annotations

import json
import os
import stat
from contextlib import contextmanager
from dataclasses import replace

from scarecrow.session_layout import ENRICHMENT, ENRICHMENT_CATALOG_SNAPSHOT

from .catalog import _parse_catalog, _payload
from .store import EnrichmentStore, LoadResult
from .validation import (
    MAX_CATALOG_BYTES,
    MAX_ITEMS,
    MAX_LINES_PER_TICK,
    EnrichmentConflictError,
    EnrichmentError,
    atomic_publish,
    decode_json,
    parse_enrichment_document,
    read_regular_file,
    validate_catalog_snapshot,
    validate_digest,
    validate_source_text,
)

FROZEN_FILENAME = ENRICHMENT_CATALOG_SNAPSHOT.name
MAX_FROZEN_BYTES = MAX_CATALOG_BYTES + 512
MAX_REBIND_SOURCES = MAX_ITEMS + MAX_LINES_PER_TICK


class RuntimeEnrichmentStore(EnrichmentStore):
    """Keep runtime lifecycle operations separate from bounded decision storage."""

    def __init__(self, recordings_root, address, recording_id, **options):
        from scarecrow.session.rename_handoff import RecordingFence

        # AddressBook IDs and transferable Trash identities are distinct.
        with RecordingFence(recordings_root).acquire(address) as permit:
            identity = permit.identity
        super().__init__(
            recordings_root, address, recording_id, fence_identity=identity, **options
        )
        self.source_identity = self._source_identity()

    def _source_identity(self):
        info = os.stat(self.directory / "transcript.jsonl", follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise EnrichmentConflictError("transcript source is not a regular file")
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    @contextmanager
    def _publication(self, fd):
        if self._source_identity() != self.source_identity:
            raise EnrichmentConflictError("transcript changed during enrichment work")
        with super()._publication(fd):
            yield

    def load(self, transcript_digest):
        """Require the retained catalog and original directory before current use."""
        result = super().load(transcript_digest)
        if result.document is not None:
            try:
                catalog = self.frozen_catalog()
                if catalog.digest != result.document.catalog_digest:
                    raise EnrichmentConflictError("frozen catalog digest changed")
            except (EnrichmentError, OSError) as exc:
                return LoadResult("stale", result.document, str(exc))
        return result

    def freeze_catalog(self, snapshot):
        """Retain the admitted snapshot once; never adopt a changed global catalog."""
        validate_catalog_snapshot(snapshot)
        raw = json.dumps(
            {
                "schema": 1,
                "recording_id": self.recording_id,
                "directory_identity": [
                    self.directory.stat().st_dev,
                    self.directory.stat().st_ino,
                ],
                "catalog": _payload(snapshot),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
        with self._guard(write=True) as fd:
            try:
                prior = self._frozen(fd)
            except FileNotFoundError:
                atomic_publish(
                    fd,
                    ENRICHMENT_CATALOG_SNAPSHOT.name,  # layout-ok: name: state-dir fd
                    raw,
                    MAX_FROZEN_BYTES,
                    publish=lambda: self._publication(fd),
                )
            else:
                if prior != snapshot:
                    raise EnrichmentConflictError("frozen catalog changed")
        return snapshot

    def frozen_catalog(self):
        """Read one bounded, identity-bound original catalog after restart."""
        with self._guard(write=False) as fd:
            return self._frozen(fd)

    def _frozen(self, fd):
        value = decode_json(
            read_regular_file(
                fd,
                ENRICHMENT_CATALOG_SNAPSHOT.name,  # layout-ok: name: state-dir fd
                MAX_FROZEN_BYTES,
            ),
            MAX_FROZEN_BYTES,
            "frozen catalog",
        )
        if (
            not isinstance(value, dict)
            or value.keys()
            != {"schema", "recording_id", "directory_identity", "catalog"}
            or type(value["schema"]) is not int
            or value["schema"] != 1
            or value["recording_id"] != self.recording_id
            or value["directory_identity"]
            != [self.directory.stat().st_dev, self.directory.stat().st_ino]
        ):
            raise EnrichmentError("frozen catalog identity or schema changed")
        return _parse_catalog(
            json.dumps(
                value["catalog"], ensure_ascii=False, separators=(",", ":")
            ).encode()
        )

    def rebind(
        self,
        *,
        previous_digest,
        transcript_digest,
        transcript_revision,
        expected_revision,
        source_entries,
    ):
        """Advance a verified prefix/revision without retargeting stored evidence.

        Every retained reference must still have its exact immutable source ID,
        digest and surface. Effective edits/deletion change navigation, never
        stored offsets or decisions. An immutable-source change refuses the
        entire rebind, leaving the last valid sidecar visibly stale.
        """
        validate_digest(previous_digest)
        validate_digest(transcript_digest)
        if (
            type(transcript_revision) is not int
            or transcript_revision < 0
            or type(expected_revision) is not int
            or expected_revision < 0
            or len(source_entries) > MAX_REBIND_SOURCES
        ):
            raise EnrichmentError("invalid rebind revision or source bound")
        with self._guard(write=True) as fd:
            document = parse_enrichment_document(
                read_regular_file(
                    fd,
                    ENRICHMENT.name,  # layout-ok: name: state-dir fd
                    2 * 1024 * 1024,
                )
            )
            if (
                document.recording_id != self.recording_id
                or document.transcript_digest != previous_digest
                or document.revision != expected_revision
            ):
                raise EnrichmentConflictError("enrichment source or revision changed")
            for item in document.items:
                source = source_entries.get(item.source_id)
                if source is None:
                    raise EnrichmentConflictError("reference source is unavailable")
                validate_source_text(source)
                if (
                    source.source_id != item.source_id
                    or source.source_digest != item.source_digest
                    or source.original_text[item.span.start : item.span.end]
                    != item.surface
                ):
                    raise EnrichmentConflictError("immutable reference source changed")
            if (
                previous_digest == transcript_digest
                and document.transcript_revision == transcript_revision
            ):
                return document
            updated = replace(
                document,
                transcript_digest=transcript_digest,
                transcript_revision=transcript_revision,
                revision=document.revision + 1,
                complete=False,
            )
            self._publish(fd, updated)
            return updated
