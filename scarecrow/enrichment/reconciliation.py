"""Post-release reconciliation, independent of protected Process checkpoints."""

from __future__ import annotations

from scarecrow.recording_effective_snapshot import overlay_document

from .matching import match_entries
from .scheduler import MAX_RECONCILE_LINES, MAX_RECONCILE_SECONDS
from .sources import from_row
from .validation import MAX_LINES_PER_TICK, EnrichmentConflictError, is_exportable


def reconcile(runtime, job):
    """Run one finite exact-source pass only after proven protected-marker release."""
    job.deadline = runtime.clock() + MAX_RECONCILE_SECONDS
    storage = runtime.storage(job)
    directory = storage.directory
    marker = directory / ".active"
    if marker.exists() or marker.is_symlink():
        raise EnrichmentConflictError("protected marker has not been released")
    with runtime.document_store._lock_session(directory):
        job.check(runtime.clock)
        doc = runtime.document_store.load_document(
            directory.name, _resolve_summary=False
        )
        if doc.has_conflict or doc.is_read_only:
            raise EnrichmentConflictError("recording source is unavailable")
        doc, _ = overlay_document(doc, directory)
        storage.freeze_catalog(job.catalog)
        loaded = storage.load(doc.source_sha256)
        if loaded.status == "invalid":
            raise EnrichmentConflictError("enrichment sidecar is invalid")
        document = loaded.document or storage.create(doc.source_sha256, job.catalog)
        # Durable retry obligation: clear completion before any rebind or match
        # work that can fail; only a successful final batch sets it again.
        if document.complete:
            document = storage.merge_proposals(
                (),
                transcript_digest=document.transcript_digest,
                expected_revision=document.revision,
                complete=False,
                source_entries={},
                catalog_snapshot=job.catalog,
            )
        referenced = {item.source_id for item in document.items}
        # Existing reference identity is checked even if the scan limit is reached.
        sources = {
            entry.entry_id: from_row(entry.to_dict())
            for entry in doc.entries
            if entry.entry_id in referenced and is_exportable(entry.to_dict())
        }
        document = storage.rebind(
            previous_digest=document.transcript_digest,
            transcript_digest=doc.source_sha256,
            transcript_revision=doc.revision,
            expected_revision=document.revision,
            source_entries=sources,
        )
        entries = [entry for entry in doc.entries if entry.entry_type == "transcript"]
        skipped = sum(not is_exportable(entry.to_dict()) for entry in entries)
        job.skipped_entries = skipped
        bounded = entries[:MAX_RECONCILE_LINES]
        incomplete = len(entries) > MAX_RECONCILE_LINES
        for start in range(0, max(1, len(bounded)), MAX_LINES_PER_TICK):
            job.check(runtime.clock)
            if marker.exists() or marker.is_symlink():
                raise EnrichmentConflictError("protected marker reappeared")
            batch = tuple(
                from_row(e.to_dict())
                for e in bounded[start : start + MAX_LINES_PER_TICK]
                if is_exportable(e.to_dict())
            )
            matches = match_entries(job.recording_id, job.catalog, batch)
            incomplete |= matches.incomplete
            done = start + MAX_LINES_PER_TICK >= len(bounded)
            document = storage.merge_proposals(
                matches.proposals,
                transcript_digest=doc.source_sha256,
                expected_revision=document.revision,
                complete=done and not incomplete,
                source_entries={source.source_id: source for source in batch},
                catalog_snapshot=job.catalog,
            )
            runtime.progress(
                job,
                "reconciling",
                revision=document.revision,
                transcript_revision=doc.revision,
                transcript_digest=doc.source_sha256,
                processed=min(start + MAX_LINES_PER_TICK, len(bounded)),
                total=len(entries),
            )
        job.incomplete = incomplete
        job.error = "reconciliation_capacity" if incomplete else None
        job.deadline = None
