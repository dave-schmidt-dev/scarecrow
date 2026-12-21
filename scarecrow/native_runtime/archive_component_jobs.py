"""Archive model intents run on the capture owner's existing post-session lane.

Lock order: root permit, capture/archive owner, session lock, publication lock.
Wait, join and child drain run outside all admission/owner mutexes.
"""

from __future__ import annotations

import json
import threading

from scarecrow.archive_model_worker import create_archive_child
from scarecrow.session_layout import ARCHIVE_JOBS
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from scarecrow.summarizer.requests import MAX_VALUE_BYTES, canonical, digest, safe_id
from scarecrow.summarizer.versions import _read_regular, _write_exclusive

from . import archive_requests as requests
from .archive_component_job_runner import ArchiveComponentJobRunnerMixin
from .archive_title_model import admitted_summary_selection
from .recording_autoname import archive_source_guard, title_admission
from .report_jobs import REPORT_COMMANDS
from .summary_admission import atomic_json

ARCHIVE_JOB_COMMANDS = (
    frozenset(
        {
            "archive_job_admit",
            "archive_job_start",
            "archive_job_status",
            "archive_job_cancel",
        }
    )
    | REPORT_COMMANDS
)


class ArchiveComponentJobsMixin(ArchiveComponentJobRunnerMixin):
    """Admission is passive; execution belongs to the existing capture owner."""

    def _init_archive_jobs(self):
        self._archive_jobs_lock = threading.RLock()
        self._archive_jobs = {}
        self._archive_start_pending = False
        self._archive_model_child_factory = create_archive_child
        self._archive_model_child = None
        self._archive_active_intent = None
        self._archive_model_lease_owned = False
        self._postprocessing_root_permit = self._postprocessing_root_worker = None
        self.document_store.trash_drain = self.drain_archive_jobs_for_trash

    def _archive_job_binding(self, recording_id=None, kind=None):
        from scarecrow import config

        selection = self.component_selection_snapshot()
        if (
            kind in {"title", "report"}
            and recording_id is not None
            and selection is not None
            and selection.asset is None
            and not selection.invalidated
        ):
            admitted = admitted_summary_selection(
                self.document_store,
                recording_id,
                getattr(self.component_processing_owner, "owner_id", None),
            )
            if admitted is not None:
                selection = admitted

        if selection is None:
            raise ValueError("qualified_existing_local_owner_required")
        job = SummaryJob(
            selection,
            GenerationSettings.for_asset(
                selection.asset,
                config.SUMMARIZER_OUTPUT_BUDGET,
                chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
            ),
        )
        if job.selection is None:
            raise ValueError("qualified_existing_local_owner_required")
        receipt = job.selection.receipt
        from .production_components import _runtime_for_asset

        if (
            not job.selection.load_verified
            or job.selection.asset is None
            or receipt is None
            or receipt.runtime != _runtime_for_asset(job.selection.asset)
            or receipt.owner_id
            != getattr(self.component_processing_owner, "owner_id", None)
        ):
            raise ValueError("qualified_existing_local_owner_required")
        return job

    def _archive_directory(self, recording_id, intent_id):
        session = self.document_store.validate_address(recording_id)
        namespace = ARCHIVE_JOBS.at(session)
        directory = namespace / safe_id(intent_id)
        if namespace.is_symlink() or directory.is_symlink():
            raise ValueError("archive_namespace_symlink")
        return directory

    def _admit_archive_job(
        self,
        *,
        recording_id,
        expected_revision,
        intent_id,
        kind,
        system,
        template,
        user_initiated=False,
        automatic=False,
        timeout=120.0,
        context_size=None,
        expected_source_sha256=None,
        expected_projection_digest=None,
        _permit,
    ):
        """Freeze bounded input, configuration and template without loading a model.

        Reports require an explicit user request. Titles are proposals; this
        service never changes catalog metadata or selects a summary version.
        """
        requested_guard = expected_source_sha256, expected_projection_digest
        title_admission(
            kind, template, user_initiated, requested_guard, automatic=automatic
        )
        if not isinstance(system, str) or not 0 < len(system.encode()) <= 16384:
            raise ValueError("archive_system_capacity")
        if type(timeout) not in (int, float) or not 0 < timeout <= 300:
            raise ValueError("archive_timeout_bounds")
        if context_size is not None and (
            type(context_size) is not int
            or not 2048 <= context_size <= requests.MAX_ARCHIVE_CONTEXT
        ):
            raise ValueError("archive_context_bounds")
        if len(canonical(template)) > 65536:
            raise ValueError("archive_template_capacity")
        intent_id = safe_id(intent_id)
        snapshot = self.document_store.snapshot_for_job(recording_id, expected_revision)
        value = snapshot.to_dict()
        archive_source_guard(value, requested_guard)
        doc = self.document_store.load_document(recording_id)
        if doc.is_read_only or doc.has_conflict:
            raise ValueError("archive_source_unavailable")
        if len(snapshot.canonical_json) > requests.MAX_ARCHIVE_INPUT_BYTES:
            raise ValueError("archive_input_capacity")
        self._register_archive_source(recording_id, value)
        job = self._archive_job_binding(recording_id, kind)
        frozen = {
            "version": 1,
            "recording_id": recording_id,
            "intent_id": intent_id,
            "kind": kind,
            "snapshot": value,
            "job": job.to_payload(),
            "system": system,
            "template": template,
            "component_template": self.component_template_snapshot(),
            "timeout": timeout,
            "user_initiated": user_initiated,
            "automatic": automatic,
            "archive_permit": {
                "identity": _permit.identity,
                "address": _permit.address,
                "generation": _permit.generation,
            },
        }
        # Gate on the prompt actually built; a caller value only lowers the ceiling.
        frozen["context_size"] = requests.context_size(
            *requests.model_request(frozen),
            job.generation,
            context_size or requests.MAX_ARCHIVE_CONTEXT,
        )
        raw = canonical(frozen)
        if len(raw) > MAX_VALUE_BYTES:
            raise ValueError("archive_input_capacity")
        return self._register_archive_job_intent(recording_id, intent_id, raw, _permit)

    def _register_archive_job_intent(self, recording_id, intent_id, raw, permit):
        """Persist any archive-lane intent in its shared lifecycle registry."""
        directory = self._archive_directory(recording_id, intent_id)
        with self._archive_jobs_lock:
            permit.check_current()
            if not self.accepting or self._archive_shutting_down:
                raise ValueError("archive_service_closed")
            if len(self._archive_jobs) >= 16 and intent_id not in self._archive_jobs:
                for old_id, old_job in list(self._archive_jobs.items()):
                    old_frozen = json.loads(old_job["raw"])
                    worker = old_job.get("worker")
                    if (
                        old_frozen.get("automatic") is True
                        and old_job["state"] in {"completed", "failed", "cancelled"}
                        and (worker is None or not worker.is_alive())
                        and old_job.get("reaped")
                    ):
                        held = old_job.pop("permit", None)
                        if held is not None:
                            held.release()
                        self._archive_jobs.pop(old_id, None)
                        break
                else:
                    raise ValueError("archive_intent_capacity")
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = directory / "intent.json"
            try:
                _write_exclusive(path, raw)
            except FileExistsError:
                if _read_regular(path) != raw:
                    raise ValueError("archive_intent_collision") from None
            previous = self._archive_jobs.get(intent_id)
            if previous and previous["raw"] != raw:
                raise ValueError("archive_intent_collision")
            if previous is None:
                self._archive_jobs[intent_id] = {
                    "raw": raw,
                    "state": "admitted",
                    "cancel": threading.Event(),
                    "error": None,
                    "permit": permit,
                    "worker": None,
                    "reaped": True,
                    "child": None,
                }
            elif previous.get("permit") is None and previous["state"] != "completed":
                previous["permit"] = permit
            frozen = json.loads(raw)
            if (
                frozen.get("kind") == "report"
                and frozen.get("template", {}).get("report_contract") == 1
            ):
                report_id = digest(raw)
                try:
                    session = self.document_store.validate_address(recording_id)
                    from scarecrow.report_templates.jobs import (
                        verify_and_reconcile_report,
                    )

                    receipt = verify_and_reconcile_report(
                        session,
                        report_id,
                        expected_frozen=frozen,
                        expected_intent_digest=report_id,
                    )
                    result_path = directory / "result.json"
                    if not result_path.exists():
                        atomic_json(
                            result_path,
                            {
                                "intent_digest": report_id,
                                "kind": "report",
                                "source_revision": frozen["snapshot"]["revision"],
                                "projection_digest": frozen["snapshot"][
                                    "projection_digest"
                                ],
                                "report": receipt,
                            },
                        )
                    result = json.loads(_read_regular(result_path))
                    if (
                        not isinstance(result, dict)
                        or result.get("intent_digest") != report_id
                        or result.get("kind") != "report"
                        or result.get("source_revision")
                        != frozen["snapshot"]["revision"]
                        or result.get("projection_digest")
                        != frozen["snapshot"]["projection_digest"]
                        or result.get("report") != receipt
                    ):
                        raise ValueError("archive_result_identity")
                    self._archive_jobs[intent_id]["state"] = "completed"
                except FileNotFoundError:
                    if (directory / "result.json").exists():
                        raise ValueError("report_artifact_changed") from None
            result_path = directory / "result.json"
            if result_path.exists():
                result = json.loads(_read_regular(result_path))
                if result.get("intent_digest") != digest(raw):
                    raise ValueError("archive_result_identity")
                self._archive_jobs[intent_id]["state"] = "completed"
                admitted = self._archive_jobs[intent_id]
                worker = admitted.get("worker")
                if worker is None or (not worker.is_alive() and admitted.get("reaped")):
                    held = admitted.pop("permit", None)
                    if held is not None:
                        held.release()
        return self.archive_job_status(intent_id)

    def _register_archive_source(self, address, snapshot):
        """Register only a proven, previously unknown supported archive address."""
        book = getattr(self.capture, "_address_book", None)
        if book is None:
            return
        resolution = book.resolve(address)
        if resolution.status == "current":
            return
        if (
            resolution.recording_id is not None
            or book.current_address(address) is not None
        ):
            raise ValueError("archive_address_fenced")
        store = self.document_store
        with store.session_lock(address):
            doc = store.load_document(address)
            if (
                doc.is_read_only
                or doc.has_conflict
                or doc.revision != snapshot["revision"]
                or doc.source_sha256 != snapshot["source_digest"]
            ):
                raise ValueError("archive_address_changed")
            book.register(address, address)
        with book.admission(address) as permit:
            if permit.status != "current":
                raise ValueError("archive_address_fenced")

    def archive_job_status(self, intent_id):
        """Return bounded progress; the event reader never waits for inference."""
        with self._archive_jobs_lock:
            job = self._archive_jobs[safe_id(intent_id)]
            frozen = json.loads(job["raw"])
            return {
                "intent_id": intent_id,
                "state": job["state"],
                "error": job["error"],
                "kind": frozen["kind"],
                "intent_digest": digest(job["raw"]),
                "result_path": str(
                    self._archive_directory(frozen["recording_id"], intent_id)
                    / "result.json"
                )
                if job["state"] == "completed"
                else None,
            }
