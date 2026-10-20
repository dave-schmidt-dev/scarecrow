"""Archive model intents run on the capture owner's existing post-session lane.

Lock order: root permit, capture/archive owner, session lock, publication lock.
Wait, join and child drain run outside all admission/owner mutexes.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time

from scarecrow.archive_model_worker import create_archive_child, drain_child
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from scarecrow.summarizer.requests import canonical, digest, safe_id
from scarecrow.summarizer.versions import _read_regular, _write_exclusive

from . import archive_requests as requests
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


class ArchiveComponentJobsMixin:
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

    def _archive_job_binding(self):
        from scarecrow import config

        job = SummaryJob(
            self.component_selection_snapshot(),
            GenerationSettings(
                config.SUMMARIZER_OUTPUT_BUDGET,
                chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
            ),
        )
        receipt = job.selection.receipt
        if (
            not job.selection.load_verified
            or job.selection.asset is None
            or receipt.runtime != "llama-cpp-python"
            or receipt.owner_id
            != getattr(self.component_processing_owner, "owner_id", None)
        ):
            raise ValueError("qualified_existing_local_owner_required")
        return job

    def _archive_directory(self, recording_id, intent_id):
        session = self.document_store.validate_address(recording_id)
        namespace = session / "archive_jobs"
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
        title_admission(kind, template, user_initiated, requested_guard)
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
        if len(snapshot.canonical_json) > 1048576:
            raise ValueError("archive_input_capacity")
        self._register_archive_source(recording_id, value)
        job = self._archive_job_binding()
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
        directory = self._archive_directory(recording_id, intent_id)
        with self._archive_jobs_lock:
            _permit.check_current()
            if not self.accepting or self._archive_shutting_down:
                raise ValueError("archive_service_closed")
            if len(self._archive_jobs) >= 16 and intent_id not in self._archive_jobs:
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
                    "permit": _permit,
                    "worker": None,
                    "reaped": True,
                    "child": None,
                }
            elif previous.get("permit") is None and previous["state"] != "completed":
                previous["permit"] = _permit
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

    def _archive_lane_available(self):
        return (
            not self._archive_start_pending
            and self._state.value in {"idle", "stopped", "discarded"}
            and self.lifecycle.active is None
            and not self._component_settings_busy
            and not self._archive_shutting_down
        )

    def _start_archive_job(self, intent_id, permit, borrowed=False):
        """Start under the owner locks; ``None`` means a borrowed permit went stale.

        ``borrowed`` marks a permit read from the job before these locks were
        taken. A finished worker's release task may have dropped and released
        it in between; installing it would hand the new worker a dead permit,
        so the caller must re-read.
        """
        with self._archive_jobs_lock, self._components_lock:
            job = self._archive_jobs[safe_id(intent_id)]
            if job["state"] in {"running", "completed"}:
                return self.archive_job_status(intent_id)
            if borrowed and job.get("permit") is not permit:
                return None
            if job.get("permit") is None:
                job["permit"] = permit
            begin = getattr(self.capture, "begin_archive_model_job", None)
            if (
                not self._archive_lane_available()
                or self._archive_model_child is not None
                or not callable(begin)
            ):
                job["state"] = "deferred"
                return self.archive_job_status(intent_id)
            job["cancel"].clear()
            job.update(state="running", error=None)
            self._archive_active_intent = intent_id
            # Reuse the existing model/settings admission slot. Component
            # inspection cannot load another backend while archive owns it.
            self._component_settings_busy = True
            self._archive_model_lease_owned = True
            if not begin(lambda: self._run_archive_job(intent_id)):
                job["state"] = "deferred"
                self._archive_active_intent = None
                self._component_settings_busy = False
                self._archive_model_lease_owned = False
            else:
                job["worker"] = self.capture._pipeline_thread
                job["reaped"] = False
            return self.archive_job_status(intent_id)

    def _archive_guards(self, frozen):
        doc = self.document_store.load_document(frozen["recording_id"])
        if doc.is_read_only or doc.has_conflict:
            raise ValueError("archive_source_unavailable")
        snapshot = self.document_store.snapshot_for_job(
            frozen["recording_id"], frozen["snapshot"]["revision"]
        )
        if canonical(snapshot.to_dict()) != canonical(frozen["snapshot"]):
            raise ValueError("archive_source_changed")
        if canonical(self._archive_job_binding().to_payload()) != canonical(
            frozen["job"]
        ):
            raise ValueError("archive_model_changed")
        if canonical(self.component_template_snapshot()) != canonical(
            frozen["component_template"]
        ):
            raise ValueError("archive_template_changed")
        from scarecrow.summarizer.backends import validate_summary_job

        validate_summary_job(SummaryJob.from_payload(frozen["job"]))

    def _run_archive_job(self, intent_id):
        child = None
        job = self._archive_jobs[intent_id]
        frozen = json.loads(job["raw"])
        with self._archive_jobs_lock:
            job["worker"] = threading.current_thread()
            job["reaped"] = False
        try:
            job["permit"].check_current()
            self.emit_status("Preparing archived " + frozen["kind"])
            self._archive_guards(frozen)
            release = getattr(self.capture, "release_archive_resident_model", None)
            if not callable(release) or not release(time.monotonic() + 4.0):
                raise ValueError("archive_resident_release_unproven")
            with self._archive_jobs_lock:
                job["permit"].check_current()
                if job["cancel"].is_set() or self._archive_start_pending:
                    raise InterruptedError("archive_cancelled")
                child = self._archive_model_child_factory(
                    SummaryJob.from_payload(frozen["job"]), frozen["context_size"]
                )
                self._archive_model_child = child
                job["child"] = child
            self.emit_status("Generating archived " + frozen["kind"])
            system, prompt = requests.model_request(frozen)
            schema = requests.response_schema(frozen)
            if schema is None:
                text = child.generate(system, prompt, timeout=frozen["timeout"])
            else:
                # Contracted output is raw JSON under a grammar, never Markdown.
                text = child.generate_request(
                    requests.ArchiveRequest(
                        system,
                        prompt,
                        schema,
                        frozen["job"]["generation"]["output_budget"],
                    ),
                    timeout=frozen["timeout"],
                )
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text.encode()) > 262144
            ):
                raise ValueError("archive_output_capacity")
            self._archive_guards(frozen)
            with self._archive_jobs_lock:
                job["permit"].check_current()
                if job["cancel"].is_set() or self._archive_start_pending:
                    raise InterruptedError("archive_cancelled")
                self._publish_archive_result(frozen, job["raw"], text)
                job.update(state="completed", error=None)
        except Exception as exc:
            code = requests.record_failure(
                exc, "archive_job_rejected", "run", frozen["kind"], intent_id
            )
            with self._archive_jobs_lock:
                job.update(
                    state="cancelled" if job["cancel"].is_set() else "failed",
                    error=code,
                )
        finally:
            reaped = (
                child is None or drain_child(child, time.monotonic() + 4.0)
            ) and not getattr(self.capture, "_archive_resident_child", None)
            with self._archive_jobs_lock:
                job["reaped"] = bool(reaped)
                if reaped and self._archive_model_child is child:
                    self._archive_model_child = None
                if reaped:
                    with self._components_lock:
                        if self._archive_model_lease_owned:
                            self._component_settings_busy = False
                            self._archive_model_lease_owned = False
                if self._archive_active_intent == intent_id:
                    self._archive_active_intent = None
                if not reaped:
                    job.update(state="failed", error="archive_resource_busy")
            self.emit_status("Archived " + frozen["kind"] + ": " + job["state"])
            if reaped:
                worker = threading.current_thread()
                # Queue failure retains authority until an explicit bounded drain.
                with contextlib.suppress(RuntimeError):
                    self._archive_executor.submit(
                        lambda: self._release_archive_worker_permit(intent_id, worker)
                    )

    def _publish_archive_result(self, frozen, raw, text):
        """Commit derived output under archive permit and source mutation lock."""
        store = self.document_store
        self._archive_jobs[frozen["intent_id"]]["permit"].check_current()
        address = frozen["recording_id"]
        book = getattr(self.capture, "_address_book", None)
        permit = (
            book.admission(address) if book is not None else contextlib.nullcontext()
        )
        with permit as resolution:
            if book is not None and resolution.status != "current":
                raise ValueError("archive_permit_changed")
            with store.session_lock(address):
                doc = store.load_document(address)
                from scarecrow.recording_effective_snapshot import (
                    effective_snapshot_for_document,
                )

                source = frozen["snapshot"]
                effective = effective_snapshot_for_document(
                    doc, store.validate_address(address)
                )
                if (
                    doc.is_read_only
                    or doc.has_conflict
                    or effective.canonical_json != canonical(source)
                ):
                    raise ValueError("archive_publication_guard")
                directory = self._archive_directory(address, frozen["intent_id"])
                with store._publish():
                    self._archive_jobs[frozen["intent_id"]]["permit"].check_current()
                    report = None
                    if (
                        frozen["kind"] == "report"
                        and frozen["template"].get("report_contract") == 1
                    ):
                        from scarecrow.report_templates.jobs import publish_report

                        report = publish_report(
                            store.validate_address(address), frozen, raw, text
                        )
                    title = {}
                    if (
                        frozen["kind"] == "title"
                        and frozen["template"].get("title_contract") == 1
                    ):
                        from .recording_autoname import archive_title_result

                        title = archive_title_result(frozen, text)
                    atomic_json(
                        directory / "result.json",
                        {
                            "intent_digest": digest(raw),
                            "kind": frozen["kind"],
                            "source_revision": source["revision"],
                            **title,
                            "projection_digest": source["projection_digest"],
                            **(
                                {"report": report}
                                if report is not None
                                else {"text": text}
                            ),
                        },
                    )

    def drain_archive_jobs_for_start(self):
        """Terminate and reap before the capture owner can open audio sources."""
        deadline = time.monotonic() + 5.0
        with self._archive_jobs_lock:
            self._archive_start_pending = True
            for job in self._archive_jobs.values():
                job["cancel"].set()
                if job["state"] in {"admitted", "deferred"}:
                    job["state"] = "cancelled"
            child = self._archive_model_child
        self.emit_status("Preparing recording resources")
        reaped = child is None or drain_child(child, deadline)
        wait = getattr(self.capture, "drain_archive_model_job", None)
        if not reaped or (callable(wait) and not wait(deadline)):
            raise RuntimeCommandError(
                RuntimeErrorCode.BUSY, "Archive resources are busy; try Record again"
            )
        with self._archive_jobs_lock:
            if self._archive_model_child is child:
                self._archive_model_child = None
            for job in self._archive_jobs.values():
                worker = job.get("worker")
                if job.get("child") is child and (
                    worker is None or not worker.is_alive()
                ):
                    job["reaped"] = True
                if job["state"] in {"completed", "failed", "cancelled"} and (
                    worker is None or (not worker.is_alive() and job.get("reaped"))
                ):
                    held = job.pop("permit", None)
                    if held is not None:
                        held.release()
            with self._components_lock:
                if (
                    self._archive_active_intent is None
                    and self._archive_model_lease_owned
                ):
                    self._component_settings_busy = False
                    self._archive_model_lease_owned = False
