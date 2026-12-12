"""Execution and cleanup for admitted archive component jobs."""

from __future__ import annotations

import contextlib
import json
import threading
import time

from scarecrow.archive_model_worker import drain_child
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.runtime_protocol import RuntimeErrorCode
from scarecrow.summarizer.backends import SummaryJob
from scarecrow.summarizer.requests import canonical, digest, safe_id

from . import archive_requests as requests
from .automatic_reports import persist_current_automatic_report_status
from .summary_admission import atomic_json


class ArchiveComponentJobRunnerMixin:
    """Run, cancel and durably publish already-admitted archive jobs."""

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
            frozen = json.loads(job["raw"])
            if (
                frozen.get("kind") == "summary_regeneration"
                and job["state"] == "cancelled"
            ):
                # A late Start must not turn a terminal user cancellation back
                # into work. Check before adopting a reacquired permit or
                # clearing the cancellation event.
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
            was_preempted = job.pop("preempted", None)
            job.update(state="running", error=None)
            self._archive_active_intent = intent_id
            # Reuse the existing model/settings admission slot. Component
            # inspection cannot load another backend while archive owns it.
            self._component_settings_busy = True
            self._archive_model_lease_owned = True
            if not begin(lambda: self._run_archive_job(intent_id)):
                job["state"] = "deferred"
                if was_preempted:
                    job["preempted"] = True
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
        if canonical(
            self._archive_job_binding(
                frozen["recording_id"], frozen["kind"]
            ).to_payload()
        ) != canonical(frozen["job"]):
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
            if frozen["kind"] == "summary_regeneration":
                from .summary_regeneration import run_archive_summary_regeneration

                self.emit_status("Generating archived summary")
                run_archive_summary_regeneration(self, intent_id, frozen, job)
            else:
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
                if job.get("user_cancelled"):
                    job.update(state="cancelled", error=code)
                elif frozen.get("automatic") is True and (
                    self._archive_start_pending or job.get("preempted")
                ):
                    job.update(state="deferred", error=None)
                elif job["cancel"].is_set():
                    job.update(state="cancelled", error=code)
                else:
                    job.update(state="failed", error=code)
        finally:
            if child is None:
                child = job.get("child")
            reaped = (
                child is None or drain_child(child, time.monotonic() + 4.0)
            ) and not getattr(self.capture, "_archive_resident_child", None)
            with self._archive_jobs_lock:
                job["reaped"] = bool(reaped)
                if reaped and self._archive_model_child is child:
                    self._archive_model_child = None
                if reaped and job.get("child") is child:
                    job["child"] = None
                if reaped:
                    with self._components_lock:
                        if self._archive_model_lease_owned:
                            self._component_settings_busy = False
                            self._archive_model_lease_owned = False
                if self._archive_active_intent == intent_id:
                    self._archive_active_intent = None
                if not reaped:
                    job.update(state="failed", error="archive_resource_busy")
            if frozen.get("automatic") is True:
                with contextlib.suppress(Exception):
                    persist_current_automatic_report_status(self, intent_id)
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
                changed = effective.canonical_json != canonical(source)
                if doc.is_read_only or doc.has_conflict or changed:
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

    def drain_archive_jobs_for_start(self, *, timeout_seconds: float = 5.0):
        """Terminate and reap before the capture owner can open audio sources."""
        if type(timeout_seconds) not in (int, float) or timeout_seconds <= 0:
            raise ValueError("invalid archive drain timeout")
        deadline = time.monotonic() + timeout_seconds
        automatic_deferred = []
        with self._archive_jobs_lock:
            self._archive_start_pending = True
            for intent_id, job in self._archive_jobs.items():
                frozen = json.loads(job["raw"])
                job["cancel"].set()
                if job["state"] in {"admitted", "deferred"}:
                    if (
                        frozen.get("kind") == "report"
                        and frozen.get("automatic") is True
                        and not job.get("user_cancelled")
                    ):
                        job["preempted"] = True
                        job["state"] = "deferred"
                        automatic_deferred.append(intent_id)
                    else:
                        # Preserve the pre-existing cancellation for pending jobs.
                        # Running jobs become deferred in their worker's unwind.
                        job["state"] = "cancelled"
                elif (
                    job["state"] == "running"
                    and frozen.get("kind") == "report"
                    and frozen.get("automatic") is True
                    and not job.get("user_cancelled")
                ):
                    # Only opted-in reports survive a capture preemption.
                    job["preempted"] = True
            child = self._archive_model_child
        drain_imports = getattr(self, "drain_audio_import_jobs_for_start", None)
        if callable(drain_imports):
            drain_imports()
        self.emit_status("Preparing recording resources")
        reaped = child is None or drain_child(child, deadline)
        wait = getattr(self.capture, "drain_archive_model_job", None)
        if not reaped or (callable(wait) and not wait(deadline)):
            raise RuntimeCommandError(
                RuntimeErrorCode.BUSY, "Archive resources are busy; try Record again"
            )
        for intent_id in automatic_deferred:
            with contextlib.suppress(Exception):
                persist_current_automatic_report_status(self, intent_id)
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

    def resume_deferred_archive_jobs(self):
        """Resume deferred archive jobs when lane availability returns."""
        if not self._archive_lane_available():
            return
        with self._archive_jobs_lock:
            deferred_ids = [
                intent_id
                for intent_id, job in self._archive_jobs.items()
                if job.get("state") == "deferred"
                and json.loads(job["raw"]).get("automatic") is True
                and not job.get("user_cancelled")
            ]
        for intent_id in deferred_ids:
            if not self._archive_lane_available():
                break
            with self._archive_jobs_lock:
                job = self._archive_jobs.get(intent_id)
                frozen = json.loads(job["raw"]) if job is not None else {}
            if frozen.get("automatic") is True:
                from .automatic_reports import (
                    _read_automatic_status,
                    _speaker_publication_is_current,
                    _update_automatic_status,
                )

                try:
                    status = (
                        _read_automatic_status(
                            self._archive_directory(frozen["recording_id"], intent_id)
                        )
                        or {}
                    )
                except Exception:
                    continue
                if not _speaker_publication_is_current(
                    self, frozen["recording_id"], status
                ):
                    continue
                with self._archive_jobs_lock:
                    job = self._archive_jobs.get(intent_id)
                    if job is None or job.get("state") != "deferred":
                        continue
                    job.update(state="admitted", error=None)
                with contextlib.suppress(Exception):
                    _update_automatic_status(
                        self,
                        frozen["recording_id"],
                        intent_id,
                        state="admitted",
                        error=None,
                    )
            with contextlib.suppress(Exception):
                self.start_archive_job(intent_id)
        if self._archive_lane_available():
            from .automatic_report_recovery import recover_automatic_reports_on_startup

            recover_automatic_reports_on_startup(self)
