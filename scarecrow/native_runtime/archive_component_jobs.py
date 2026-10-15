"""Archive model intents run on the capture owner's existing post-session lane.

Lock order: archive admission, capture owner; publication additionally takes the
address permit, then the document session lock. Never join a child under a lock.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time

from scarecrow.archive_model_worker import create_archive_child, drain_child
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.recording_document import validate_fields
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeResponse
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from scarecrow.summarizer.requests import canonical, digest, safe_id
from scarecrow.summarizer.versions import _read_regular, _write_exclusive

from .recording_autoname import archive_source_guard, title_admission
from .report_jobs import REPORT_COMMANDS, dispatch_report_command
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

    def admit_archive_job(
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
        context_size=16384,
        expected_source_sha256=None,
        expected_projection_digest=None,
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
        if type(context_size) is not int or not 2048 <= context_size <= 131072:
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
        if context_size <= job.generation.output_budget + 512:
            raise ValueError("archive_context_capacity")
        if (
            len(snapshot.canonical_json)
            + len(system.encode())
            + len(canonical(template))
            > (context_size - job.generation.output_budget - 512)
            * job.generation.chars_per_token
        ):
            raise ValueError("archive_context_capacity")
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
            "context_size": context_size,
            "user_initiated": user_initiated,
        }
        raw = canonical(frozen)
        directory = self._archive_directory(recording_id, intent_id)
        with self._archive_jobs_lock:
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
                }
            result_path = directory / "result.json"
            if result_path.exists():
                result = json.loads(_read_regular(result_path))
                if result.get("intent_digest") != digest(raw):
                    raise ValueError("archive_result_identity")
                self._archive_jobs[intent_id]["state"] = "completed"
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

    def start_archive_job(self, intent_id):
        """Try the shared post-session lane; deferred jobs retain their exact intent."""
        with self._archive_jobs_lock, self._components_lock:
            job = self._archive_jobs[safe_id(intent_id)]
            if job["state"] in {"running", "completed"}:
                return self.archive_job_status(intent_id)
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
        try:
            self.emit_status("Preparing archived " + frozen["kind"])
            self._archive_guards(frozen)
            release = getattr(self.capture, "release_archive_resident_model", None)
            if not callable(release) or not release(time.monotonic() + 4.0):
                raise ValueError("archive_resident_release_unproven")
            with self._archive_jobs_lock:
                if job["cancel"].is_set() or self._archive_start_pending:
                    raise InterruptedError("archive_cancelled")
                child = self._archive_model_child_factory(
                    SummaryJob.from_payload(frozen["job"]), frozen["context_size"]
                )
                self._archive_model_child = child
            self.emit_status("Generating archived " + frozen["kind"])
            from .recording_autoname import archive_public_request

            if (
                frozen["kind"] == "report"
                and frozen["template"].get("report_contract") == 1
            ):
                from scarecrow.report_templates.jobs import model_request

                system, prompt = model_request(frozen)
            else:
                system, prompt = archive_public_request(frozen)
            text = child.generate(
                system,
                prompt,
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
                if job["cancel"].is_set() or self._archive_start_pending:
                    raise InterruptedError("archive_cancelled")
                self._publish_archive_result(frozen, job["raw"], text)
                job.update(state="completed", error=None)
        except Exception as exc:
            with self._archive_jobs_lock:
                job.update(
                    state="cancelled" if job["cancel"].is_set() else "failed",
                    error="archive_timeout"
                    if isinstance(exc, TimeoutError)
                    else "archive_job_rejected",
                )
        finally:
            reaped = (
                child is None or drain_child(child, time.monotonic() + 4.0)
            ) and not getattr(self.capture, "_archive_resident_child", None)
            with self._archive_jobs_lock:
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

    def _publish_archive_result(self, frozen, raw, text):
        """Commit derived output under archive permit and source mutation lock."""
        store = self.document_store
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

    def cancel_archive_job(self, intent_id):
        """Signal cancellation immediately; Start performs the bounded drain."""
        with self._archive_jobs_lock:
            job = self._archive_jobs[safe_id(intent_id)]
            job["cancel"].set()
            if job["state"] != "completed":
                job["state"] = "cancelled"
            child = (
                self._archive_model_child
                if self._archive_active_intent == intent_id
                else None
            )
        if child is not None:
            # Cancellation acknowledgement never waits on the pipe or C call.
            self._archive_executor.submit(
                lambda: drain_child(child, time.monotonic() + 4.0)
            )
        return self.archive_job_status(intent_id)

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
            with self._components_lock:
                if (
                    self._archive_active_intent is None
                    and self._archive_model_lease_owned
                ):
                    self._component_settings_busy = False
                    self._archive_model_lease_owned = False

    def dispatch_archive_job(self, command):
        """Passive admission and nonblocking start/status/cancel bridge operations."""
        if command.name.value in REPORT_COMMANDS:
            return dispatch_report_command(self, command)
        try:
            p = dict(command.payload)
            if command.name.value == "archive_job_admit":
                validate_fields(
                    p,
                    {
                        "recording_id": str,
                        "expected_revision": int,
                        "intent_id": str,
                        "kind": str,
                        "system": str,
                        "template": dict,
                    },
                    {
                        "user_initiated": bool,
                        "timeout": float,
                        "context_size": int,
                        "expected_source_sha256": str,
                        "expected_projection_digest": str,
                    },
                )
                result = self.admit_archive_job(**p)
            else:
                validate_fields(p, {"intent_id": str}, {})
                action = {
                    "archive_job_start": self.start_archive_job,
                    "archive_job_status": self.archive_job_status,
                    "archive_job_cancel": self.cancel_archive_job,
                }[command.name.value]
                result = action(p["intent_id"])
            return RuntimeResponse(
                command.request_id,
                True,
                self.state,
                payload=result,
                command=command.name.value,
            )
        except (ValueError, TypeError, KeyError, OSError):
            return RuntimeResponse(
                command.request_id,
                False,
                self.state,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error="archive_job_rejected",
                command=command.name.value,
            )
