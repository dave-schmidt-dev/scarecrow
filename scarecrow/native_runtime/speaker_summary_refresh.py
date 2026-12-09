"""Drive the existing archive summary queue after committed speaker corrections."""

from __future__ import annotations

import contextlib
import hashlib
import logging
import threading
import time

from scarecrow.runtime_protocol import CommandName, RuntimeCommand

from .summary_regeneration import dispatch_summary_regeneration


class SpeakerSummaryRefresh:
    """Coalesce edits without holding command workers or the model owner lane."""

    def __init__(self, runtime, *, debounce=0.5, timeout=600.0):
        self.runtime = runtime
        self.debounce = debounce
        self.timeout = timeout
        self.condition = threading.Condition()
        self.pending = {}
        self.jobs = {}
        self.seen = set()
        self.release_recovery_inflight = set()
        self.worker = None
        self.closed = False

    def recover_pending_release(self, address):
        """Recover a persisted release while coalescing only in-flight reads."""
        from pathlib import Path

        from scarecrow.recording_live_publication import (
            active_marker_present,
            load_selected_summary_release_proof,
            retry_live_speaker_publication,
        )

        claimed = False
        try:
            session = self.runtime.document_store.validate_address(address)
            if active_marker_present(session):
                return
            proof = load_selected_summary_release_proof(Path(session))
            if proof is None:
                return
            with self.condition:
                if self.closed or address in self.release_recovery_inflight:
                    return
                self.release_recovery_inflight.add(address)
                claimed = True
            publication = retry_live_speaker_publication(
                Path(session), self.runtime.document_store, proof
            )
            if publication.published and publication.gate_persisted:
                self.runtime.resume_deferred_archive_jobs()
        except Exception:
            logging.getLogger(__name__).warning(
                "Could not recover released speaker publication for %s",
                address,
                exc_info=True,
            )
        finally:
            if claimed:
                with self.condition:
                    self.release_recovery_inflight.discard(address)

    def request(self, address, revision):
        """Never let refresh admission invalidate a persisted correction."""
        try:
            self._request(address, revision)
        except Exception:
            logging.getLogger(__name__).exception(
                "Could not queue speaker summary refresh"
            )
            self._notice(
                "Speaker correction saved. Summary refresh failed; "
                "use Regenerate summary to retry.",
                warning=True,
            )

    def _request(self, address, revision):
        """Schedule only after persistence; duplicate receipts never launch twice."""
        key = (address, revision)
        with self.condition:
            if self.closed or key in self.seen:
                return
            if len(self.pending) >= 16 and address not in self.pending:
                self._notice(
                    "Speaker correction saved. Summary queue is full; "
                    "retry regeneration.",
                    warning=True,
                )
                return
            self.seen.add(key)
            # Bound receipt memory without evicting active edits.
            if len(self.seen) > 256:
                self.seen = {(a, value[0]) for a, value in self.pending.items()} | {key}
            self.pending[address] = (revision, time.monotonic())
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(
                    target=self._run, name="speaker-summary-refresh", daemon=True
                )
                self.worker.start()
            self.condition.notify_all()
        self._notice("Speaker correction saved. Summary refresh queued.")

    def close(self):
        """Stop dispatch and let the existing archive shutdown drain inference."""
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            worker = self.worker
        if worker and worker is not threading.current_thread():
            worker.join(timeout=1.0)

    def _notice(self, message, *, warning=False):
        with contextlib.suppress(Exception):
            self.runtime.emit_status(message, warning=warning)

    def _finish(self, address, requested, message=None, *, warning=False):
        with self.condition:
            self.jobs.pop(address, None)
            if self.pending.get(address) != requested:
                return
            self.pending.pop(address, None)
        if message:
            self._notice(message, warning=warning)

    def _run(self):
        try:
            while True:
                with self.condition:
                    if self.closed or not self.pending:
                        self.worker = None
                        return
                    pending = list(self.pending.items())
                for address, requested in pending:
                    if self.closed:
                        return
                    try:
                        self._advance(address, requested)
                    except Exception:
                        job = self.jobs.get(address)
                        if job:
                            with contextlib.suppress(Exception):
                                self.runtime.cancel_archive_job(job[1])
                        self._finish(
                            address,
                            requested,
                            "Speaker correction saved. Summary refresh failed; "
                            "use Regenerate summary to retry.",
                            warning=True,
                        )
                with self.condition:
                    if not self.closed:
                        self.condition.wait(timeout=0.25)
        finally:
            if self.closed:
                for _, intent in list(self.jobs.values()):
                    with contextlib.suppress(Exception):
                        self.runtime.cancel_archive_job(intent)

    def _advance(self, address, requested):
        runtime = self.runtime
        revision, queued_at = requested
        with self.condition:
            if self.pending.get(address) != requested:
                return
        if time.monotonic() - queued_at > self.timeout:
            raise TimeoutError("speaker_summary_refresh_timeout")
        active = self.jobs.get(address)
        if active:
            job_revision, intent = active
            if job_revision != revision:
                runtime.cancel_archive_job(intent)
                self.jobs.pop(address, None)
                return
            status = runtime.archive_job_status(intent)
            if status["state"] in {"admitted", "deferred"}:
                runtime.start_archive_job(intent)
            elif status["state"] == "completed":
                runtime.live_publisher.resync_for_read(
                    address, reason="speaker_summary_refreshed"
                )
                self._finish(
                    address, requested, "Summary refreshed after speaker correction."
                )
            elif status["state"] in {"failed", "cancelled"}:
                raise RuntimeError("speaker_summary_refresh_failed")
            return
        if (
            time.monotonic() - queued_at < self.debounce
            or not runtime._archive_lane_available()
        ):
            return
        doc = runtime.document_store.load_document(address)
        snapshot = runtime.document_store.snapshot_for_job(address, doc.revision)
        value = snapshot.to_dict()
        if not value.get("summary_text") or (
            snapshot.selected_summary_version_id
            and not value.get("selected_summary_stale")
        ):
            self._finish(address, requested)
            return
        identity = f"{address}\0{doc.revision}\0{snapshot.input_digest}"
        intent = "speaker-refresh-" + hashlib.sha256(identity.encode()).hexdigest()
        response = dispatch_summary_regeneration(
            runtime,
            RuntimeCommand(
                CommandName.RECORDING_SUMMARY_REGENERATE,
                intent,
                {
                    "recording_id": address,
                    "expected_revision": doc.revision,
                    "expected_input_digest": snapshot.input_digest,
                    "intent_id": intent,
                    "trigger": "explicit",
                },
            ),
        )
        if not response.ok:
            raise RuntimeError("speaker_summary_refresh_rejected")
        self.jobs[address] = (revision, response.payload["intent_id"])
        self._notice("Refreshing summary after speaker correction…")
