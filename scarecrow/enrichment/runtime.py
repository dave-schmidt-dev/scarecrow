"""Capture-scoped deterministic enrichment with no capture-owned worker waits."""

from __future__ import annotations

import itertools
import logging
import threading
import time

from scarecrow.recording_document import RecordingDocumentError

from .matching import match_entries
from .persistence import RuntimeEnrichmentStore
from .scheduler import (
    MAX_PENDING_LINES,
    MAX_TICKS_PER_RUN,
    EnrichmentJob,
    PublicationGate,
)
from .settings import EnrichmentSettings, freeze_settings
from .sources import effective_sources, from_row
from .validation import (
    MAX_LINES_PER_TICK,
    EnrichmentConflictError,
    is_exportable,
    validate_catalog_snapshot,
)

log = logging.getLogger(__name__)
RECONCILE_RETRY_BASE_SECONDS = 0.1
RECONCILE_RETRY_MAX_SECONDS = 30.0
# Startup recovery is one bounded background pass, never part of construction.
MAX_RECOVERY_SCAN_DIRECTORIES = 1000
MAX_RECOVERY_JOBS = 32


class EnrichmentRuntime:
    """Own only local enrichment tokens, queues and immutable catalog snapshots."""

    def __init__(
        self,
        document_store,
        address_book,
        emit,
        *,
        settings=None,
        catalog=None,
        executor=None,
        clock=time.monotonic,
    ):
        self.document_store = document_store
        self.address_book = address_book
        self.emit = emit
        self.cache_lock = threading.Lock()
        self.settings = settings or EnrichmentSettings()
        if catalog is not None:
            try:
                validate_catalog_snapshot(catalog)
            except ValueError:
                log.warning("Enrichment catalog rejected; capture remains available")
                catalog = None
        self.catalog = catalog
        self.clock = clock
        self._executor = executor
        self._executor_lock = threading.Lock()
        self.gate = PublicationGate(clock=lambda: self.clock())
        self.job = None
        self._recovery_jobs = []
        self.pending = None
        self.closed = False
        self.epoch = 0
        self.start_pending = False
        self._retry_lock = threading.Lock()
        self._retry_attempts = {}
        self._retry_timers = {}
        self._submit(self._resume_incomplete)

    def cache_configuration(self, settings, catalog):
        """Publish a verified immutable pair; no file I/O under the Start cache lock."""
        with self.cache_lock:
            self.settings, self.catalog = settings, catalog

    def admit_start(self, operation_id, generation):
        """Cancel the previous job before opening a new capture resource graph."""
        with self.gate._lock:
            if self.job is not None:
                self.job.cancelled.set()
            for job in self._recovery_jobs:
                job.cancelled.set()
            self._recovery_jobs.clear()
            self.epoch += 1
            epoch = self.epoch
            self.job = None
            self.pending = None
            self.start_pending = True
        pending = None
        with self.cache_lock:
            settings, catalog = self.settings, self.catalog
        if not self.closed and settings.mode == "local_catalog":
            try:
                frozen = freeze_settings(settings, catalog)
                pending = (operation_id, generation, frozen.catalog)
            except ValueError:
                log.warning("Enrichment unavailable: admitted catalog is missing")
                pending = (operation_id, generation, None)
        with self.gate._lock:
            if self.epoch == epoch and not self.closed:
                self.pending = pending

    def attach(self, recording_id, address, provider, *, session=None):
        """Attach the existing persisted-line mirror; perform no filesystem work."""
        if self.pending is not None:
            operation, generation, catalog = self.pending
            self.job = EnrichmentJob(
                recording_id,
                address,
                operation,
                generation,
                catalog,
                provider=provider,
                session=session,
            )

    def started(self):
        """Enable queued work only after the capture owner's Start succeeded."""
        self.start_pending = False
        if self.job is not None and not self.job.cancelled.is_set():
            self.job.confirmed = True
            if self.job.catalog is None:
                self.job.incomplete = True
                self.job.error = "catalog_unavailable"
                self.progress(self.job, "unavailable")
            else:
                self._schedule(self.job)
        self.pending = None

    def cancel(self):
        """Invalidate late publication; never join a worker or wait for file I/O."""
        with self.gate._lock:
            if self.job is not None:
                self.job.cancelled.set()
            for job in self._recovery_jobs:
                job.cancelled.set()
            self._recovery_jobs.clear()
            self.pending = None
            self.start_pending = False

    def enqueue(self, recording_id, source_id, count, prefix_digest):
        """Record a bounded source ID after exact persisted-line acceptance."""
        job = self.job
        if (
            job is None
            or job.catalog is None
            or job.recording_id != recording_id
            or job.cancelled.is_set()
        ):
            return
        with job.lock:
            if count <= job.seen_count:
                return
            job.seen_count, job.prefix_digest = count, prefix_digest
            if len(job.queue) >= MAX_PENDING_LINES:
                job.incomplete = True
                job.error = "live_queue_capacity"
            else:
                job.queue.append(source_id)
        if job.confirmed:
            self._schedule(job)

    def after_release(self, address, *, session=None):
        """Queue reconciliation after marker removal; do not read or wait here."""
        job = self.job
        if (
            job is not None
            and job.catalog is not None
            and not job.cancelled.is_set()
            and job.session is session
        ):
            job.address = address
            with job.lock:
                job.released = True
            self._schedule(job)

    def _submit(self, callback):
        """Queue one callable on the single enrichment worker, creating it lazily."""
        with self._executor_lock:
            if self._executor is None:
                from scarecrow.native_runtime.archive_executor import (
                    ArchiveExecutor,
                )

                self._executor = ArchiveExecutor(max_workers=1)
            executor = self._executor
        return executor.submit(callback)

    def _schedule(self, job):
        with job.lock:
            if job.scheduled or not job.confirmed or job.cancelled.is_set():
                return
            job.scheduled = True
        try:
            self._submit(lambda: self._run(job))
        except Exception:
            with job.lock:
                job.scheduled = False
                job.incomplete = True
                job.error = "worker_capacity"
            log.warning("Enrichment work could not be queued", exc_info=True)

    def _retry_reconcile(self, job):
        """Retry failed released work after a capped exponential delay."""
        with self._retry_lock:
            if self.closed or job.cancelled.is_set() or id(job) in self._retry_timers:
                return
            attempt = self._retry_attempts.get(id(job), 0)
            self._retry_attempts[id(job)] = attempt + 1
            delay = min(
                RECONCILE_RETRY_BASE_SECONDS * 2 ** min(attempt, 8),
                RECONCILE_RETRY_MAX_SECONDS,
            )
            timer = threading.Timer(delay, self._schedule_after_retry, (job,))
            timer.daemon = True
            self._retry_timers[id(job)] = timer
            timer.start()

    def _schedule_after_retry(self, job):
        with self._retry_lock:
            self._retry_timers.pop(id(job), None)
            if self.closed or job.cancelled.is_set():
                return
        self._schedule(job)

    def _resume_incomplete(self):
        """Resume reconciliations a previous process left incomplete on disk.

        Runs once on the enrichment worker after construction. Only sidecars
        still marked incomplete are resumed: live enrichment and reconciliation
        both write ``complete=False`` before work that can fail, and only a
        successful reconciliation sets it back. A complete sidecar whose
        transcript was edited later is left visibly stale, not retried.
        """
        if self.closed:
            return
        root = self.document_store.recordings_root
        try:
            directories = sorted(root.iterdir())
        except OSError:
            log.warning("Could not scan enrichment retry state", exc_info=True)
            return
        book = self.address_book()
        resumed = 0
        for directory in itertools.islice(directories, MAX_RECOVERY_SCAN_DIRECTORIES):
            if self.closed or resumed >= MAX_RECOVERY_JOBS:
                return
            if (
                directory.name.startswith(".")
                or directory.is_symlink()
                or not directory.is_dir()
                or (directory / ".active").exists()
                or (directory / ".active").is_symlink()
            ):
                continue
            try:
                job = self._recovery_job(book, root, directory)
            except (OSError, ValueError, RecordingDocumentError):
                log.warning(
                    "Could not restore enrichment retry for %s",
                    directory.name,
                    exc_info=True,
                )
                continue
            if job is None:
                continue
            with self.gate._lock:
                if self.closed:
                    return
                self._recovery_jobs.append(job)
            resumed += 1
            self._schedule(job)

    def _recovery_job(self, book, root, directory):
        """Return a released job for one incomplete sidecar, or None."""
        resolution = book.resolve(directory.name)
        if resolution.status != "current" or resolution.recording_id is None:
            return None
        document = self.document_store.load_document(
            resolution.address, _resolve_summary=False
        )
        if document.has_conflict or document.is_read_only:
            return None
        storage = RuntimeEnrichmentStore(
            root, resolution.address, resolution.recording_id
        )
        loaded = storage.load(document.source_sha256)
        # A reconcile that failed before rebind leaves the incomplete sidecar on
        # the previous transcript digest; that is still its retry obligation.
        pending = loaded.status == "valid" or (
            loaded.status == "stale" and loaded.error == "transcript digest changed"
        )
        if loaded.document is None or loaded.document.complete or not pending:
            return None
        return EnrichmentJob(
            resolution.recording_id,
            resolution.address,
            f"retry-{loaded.document.revision}",
            0,
            storage.frozen_catalog(),
            confirmed=True,
            released=True,
        )

    def _run(self, job):
        failed = False
        reconciling = False
        try:
            job.check(self.clock)
            self.progress(job, "running")
            self.storage(job).freeze_catalog(job.catalog)
            for _tick in range(MAX_TICKS_PER_RUN):
                job.check(self.clock)
                with job.lock:
                    released = job.released
                    if released:
                        job.released = False
                        # Reconciliation covers the full immutable source.
                        job.queue.clear()
                        selected = []
                    else:
                        selected = [
                            job.queue.popleft()
                            for _ in range(min(len(job.queue), MAX_LINES_PER_TICK))
                        ]
                if selected:
                    self._live_batch(job, selected)
                elif released:
                    from .reconciliation import reconcile

                    reconciling = True
                    reconcile(self, job)
                    break
                else:
                    break
            self.progress(job, "incomplete" if job.incomplete else "idle")
        except Exception as exc:
            failed = True
            job.incomplete = True
            job.error = type(exc).__name__
            if reconciling and not job.cancelled.is_set():
                with job.lock:
                    job.released = True
            self.progress(job, "cancelled" if job.cancelled.is_set() else "incomplete")
            if not job.cancelled.is_set():
                log.warning(
                    "Enrichment retained its previous valid sidecar", exc_info=True
                )
        finally:
            with job.lock:
                job.scheduled = False
                again = (
                    not failed
                    and (bool(job.queue) or job.released)
                    and not job.cancelled.is_set()
                )
            if not failed:
                with self._retry_lock:
                    self._retry_attempts.pop(id(job), None)
            if again:
                self._schedule(job)
            elif failed and reconciling and not job.cancelled.is_set():
                self._retry_reconcile(job)

    def resolve(self, recording_id, address=None):
        """Resolve the immutable recording key through the existing address book."""
        book = self.address_book()
        current = book.current_address(recording_id)
        if current is None:
            resolution = book.resolve(address or recording_id)
            if (
                resolution.recording_id != recording_id
                or resolution.status != "current"
            ):
                raise EnrichmentConflictError("recording identity is unavailable")
            current = resolution.address
        accepted = book.resolve(current)
        if (
            accepted.status != "current"
            or accepted.recording_id != recording_id
            or accepted.address != current
        ):
            raise EnrichmentConflictError("recording handoff is not current")
        if address is not None:
            resolution = book.resolve(address)
            if resolution.recording_id != recording_id:
                raise EnrichmentConflictError("recording address identity changed")
        self.document_store.validate_address(current)
        return current

    def storage(self, job):
        address = self.resolve(job.recording_id, job.address)
        return RuntimeEnrichmentStore(
            self.document_store.recordings_root,
            address,
            job.recording_id,
            publication_guard=lambda: self.gate.publication(job),
        )

    def _live_batch(self, job, selected):
        storage = self.storage(job)
        directory = storage.directory
        # This lock belongs to the old recording, never to next Start admission.
        with self.document_store._lock_session(directory):
            job.check(self.clock)
            keys = tuple(dict.fromkeys((*job.sources, *selected)))
            digest, rows = job.provider(keys)
            originals = {}
            skipped = 0
            for key, row in rows.items():
                if row["entry_type"] != "transcript":
                    continue
                if is_exportable(row):
                    originals[key] = from_row(row)
                else:
                    skipped += 1
            revision, sources, corrected_skipped = effective_sources(
                directory, originals
            )
            job.skipped_entries = getattr(job, "skipped_entries", 0) + skipped
            job.skipped_entries += corrected_skipped
            storage.freeze_catalog(job.catalog)
            loaded = storage.load(digest)
            document = loaded.document
            if loaded.status == "invalid":
                raise EnrichmentConflictError("enrichment sidecar is invalid")
            if document is None:
                document = storage.create(digest, job.catalog)
            document = storage.rebind(
                previous_digest=document.transcript_digest,
                transcript_digest=digest,
                transcript_revision=revision,
                expected_revision=document.revision,
                source_entries=sources,
            )
            batch = tuple(sources[key] for key in selected if key in sources)
            matches = match_entries(job.recording_id, job.catalog, batch)
            document = storage.merge_proposals(
                matches.proposals,
                transcript_digest=digest,
                expected_revision=document.revision,
                complete=False,
                source_entries={s.source_id: s for s in batch},
                catalog_snapshot=job.catalog,
            )
            job.sources = {
                item.source_id: sources[item.source_id] for item in document.items
            }
            job.incomplete |= matches.incomplete
        self.progress(
            job,
            "running",
            revision=document.revision,
            transcript_revision=revision,
            transcript_digest=digest,
        )

    def progress(self, job, status, **fields):
        """Emit bounded identity/progress only; paged commands carry reference items."""
        job.status = status
        if job.cancelled.is_set() or self.closed:
            return
        self.emit(
            recording_id=job.recording_id,
            operation_id=job.operation_id,
            generation=job.generation,
            status=status,
            incomplete=job.incomplete,
            reason=job.error,
            skipped_entries=getattr(job, "skipped_entries", 0),
            **fields,
        )

    def close(self):
        """Fence shutdown without a capture-path worker join."""
        self.closed = True
        self.cancel()
        with self._retry_lock:
            timers = tuple(self._retry_timers.values())
            self._retry_timers.clear()
        for timer in timers:
            timer.cancel()
        if self._executor is not None:
            self._executor.shutdown(0.0)
