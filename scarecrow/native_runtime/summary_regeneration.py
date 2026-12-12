"""Run immutable summary regeneration on the shared archive owner lane."""

from __future__ import annotations

import contextlib
import json
import re

from scarecrow.recording_document import DocumentConflictError, validate_fields
from scarecrow.recording_root_summary import legacy_root_summary
from scarecrow.runtime_protocol import RuntimeResponse
from scarecrow.summarizer.backends import GenerationSettings, SummaryJob
from scarecrow.summarizer.generation import generate_summary_version
from scarecrow.summarizer.requests import canonical, digest, safe_id
from scarecrow.summarizer.stored_snapshot import compact_snapshot

from .summary_admission import atomic_json, load_admission, persist_admission

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SUMMARY_KIND = "summary_regeneration"
_MAX_COALESCED_INTENTS = 256


def dispatch_summary_regeneration(runtime, command):
    """Admit and start one revision-bound regeneration without blocking inference."""
    payload = command.payload
    validate_fields(
        payload,
        {
            "recording_id": str,
            "expected_revision": int,
            "expected_input_digest": str,
            "intent_id": str,
            "trigger": str,
        },
        {"context": str, "task_guidance": str, "context_budget": int},
    )
    recording_id = payload["recording_id"]
    revision = payload["expected_revision"]
    input_digest = payload["expected_input_digest"]
    intent_id = safe_id(payload["intent_id"])
    trigger = payload["trigger"]
    if trigger not in {"sealed_transcript", "explicit"}:
        raise ValueError("invalid_summary_regeneration_trigger")
    if (
        type(revision) is not int
        or revision < 0
        or _SHA256.fullmatch(input_digest) is None
        or len(payload.get("context", "").encode()) > 32768
        or len(payload.get("task_guidance", "").encode()) > 32768
    ):
        raise ValueError("invalid_summary_regeneration_identity")
    budget = payload.get("context_budget")
    if budget is not None and (type(budget) is not int or not 2048 <= budget <= 524288):
        raise ValueError("invalid_summary_context_budget")

    existing = _existing_job(runtime, intent_id, recording_id, revision, input_digest)
    if existing is not None:
        state = existing["state"]
        status = (
            runtime.start_archive_job(intent_id)
            if state in {"admitted", "deferred"}
            else runtime.archive_job_status(intent_id)
        )
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=status,
            command=command.name.value,
        )
    active = _coalesced_job_for_input(
        runtime, intent_id, recording_id, revision, input_digest
    )
    if active is not None:
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=runtime.archive_job_status(active),
            command=command.name.value,
        )

    snapshot = runtime.document_store.snapshot_for_job(recording_id, revision)
    if snapshot.input_digest != input_digest:
        raise DocumentConflictError("summary_input_changed")
    session = runtime.document_store.validate_address(recording_id)
    if trigger == "sealed_transcript" and _preserve_selected_summary(
        session, snapshot.selected_summary_version_id
    ):
        identity = canonical(
            {
                "recording_id": recording_id,
                "snapshot": snapshot.to_dict(),
                "intent_id": intent_id,
                "trigger": trigger,
            }
        )
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload={
                "intent_id": intent_id,
                "intent_digest": digest(identity),
                "kind": _SUMMARY_KIND,
                "state": "preserved",
                "error": "selected_summary_preserved",
                "result_path": None,
            },
            command=command.name.value,
        )
    job = _summary_job(runtime)
    from scarecrow.prior_context.admission import admit_with_prior_context
    from scarecrow.summarizer.live_draft import load_live_draft

    admission = admit_with_prior_context(
        runtime.document_store,
        recording_id,
        session,
        job,
        admission_id_factory=lambda: intent_id,
        context_budget=budget,
        context=payload.get("context", ""),
        task_guidance=payload.get("task_guidance", ""),
        live_draft=load_live_draft(session),
        template=runtime.component_template_snapshot(),
    )
    admitted = admission.to_dict()
    admitted_snapshot = admitted.get("snapshot", {})
    if (
        admitted.get("recording_id") != recording_id
        or admitted.get("expected_revision") != revision
        or admitted_snapshot != compact_snapshot(snapshot.to_dict())
        or admitted_snapshot.get("input_digest") != input_digest
        or admitted_snapshot.get("selected_summary_version_id")
        != snapshot.selected_summary_version_id
    ):
        raise DocumentConflictError("summary_input_changed")
    admission_ref = persist_admission(runtime.document_store, admission)
    status = _admit_summary_regeneration_job(
        runtime,
        recording_id=recording_id,
        expected_revision=revision,
        input_digest=input_digest,
        intent_id=intent_id,
        admission_ref=admission_ref,
        job=job,
        context_budget=admission.to_dict()["context_budget"],
    )
    started = runtime.start_archive_job(intent_id)
    return RuntimeResponse(
        command.request_id,
        True,
        runtime.state,
        payload=started or status,
        command=command.name.value,
    )


def _summary_job(runtime):
    """Freeze the exact selected, qualified summary owner and settings."""
    from scarecrow import config

    selection = runtime.component_selection_snapshot()
    job = SummaryJob(
        selection,
        GenerationSettings.for_asset(
            selection.asset,
            config.SUMMARIZER_OUTPUT_BUDGET,
            chars_per_token=config.SUMMARIZER_CHARS_PER_TOKEN,
        ),
    )
    if (
        not job.selection.load_verified
        or getattr(runtime.component_processing_owner, "owner_id", None)
        != job.selection.receipt.owner_id
    ):
        raise ValueError("qualified_existing_owner_required")
    return job


def _preserve_selected_summary(session, selected_version_id):
    """Keep human and provenance-unknown selections after transcript edits."""
    if selected_version_id is None:
        return legacy_root_summary(session) is not None
    from scarecrow.summarizer.versions import read_summary_version

    version = read_summary_version(session, selected_version_id)
    return version.manifest.get("origin", "unknown") not in {"model", "targeted"}


def _existing_job(runtime, intent_id, recording_id, revision, input_digest):
    """Coalesce retries of the same queued identity; reject identity reuse."""
    with runtime._archive_jobs_lock:
        job = runtime._archive_jobs.get(intent_id)
        if job is None:
            return None
        frozen = json.loads(job["raw"])
        if not _same_summary_identity(frozen, recording_id, revision, input_digest):
            raise ValueError("summary_regeneration_identity_collision")
        return job


def _coalesced_job_for_input(runtime, request_id, recording_id, revision, input_digest):
    """Bind each distinct request to its active input through terminal status."""
    with runtime._archive_jobs_lock:
        for intent_id, job in runtime._archive_jobs.items():
            aliases = job.get("coalesced_intents", ())
            if request_id in aliases:
                frozen = json.loads(job["raw"])
                if not _same_summary_identity(
                    frozen, recording_id, revision, input_digest
                ):
                    raise ValueError("summary_regeneration_identity_collision")
                return intent_id

        for intent_id, job in runtime._archive_jobs.items():
            frozen = json.loads(job["raw"])
            if _same_summary_identity(
                frozen, recording_id, revision, input_digest
            ) and job["state"] in {"admitted", "deferred", "running"}:
                if request_id != intent_id:
                    aliases = job.setdefault("coalesced_intents", set())
                    if request_id in aliases:
                        return intent_id
                    if len(aliases) >= _MAX_COALESCED_INTENTS:
                        raise ValueError("archive_intent_capacity")
                    aliases.add(request_id)
                return intent_id
    return None


def _same_summary_identity(frozen, recording_id, revision, input_digest):
    """Match the request identity shared by owner and coalesced retries."""
    snapshot = frozen.get("snapshot", {})
    return (
        frozen.get("kind") == _SUMMARY_KIND
        and frozen.get("recording_id") == recording_id
        and snapshot.get("revision") == revision
        and snapshot.get("input_digest") == input_digest
    )


def _admit_summary_regeneration_job(
    runtime,
    *,
    recording_id,
    expected_revision,
    input_digest,
    intent_id,
    admission_ref,
    job,
    context_budget,
):
    """Persist a summary intent in the archive runner's existing status store."""
    permit = runtime.document_store.trash_fence.acquire(recording_id)
    try:
        snapshot = runtime.document_store.snapshot_for_job(
            recording_id, expected_revision
        )
        if snapshot.input_digest != input_digest:
            raise DocumentConflictError("summary_input_changed")
        document = runtime.document_store.load_document(recording_id)
        if document.is_read_only or document.has_conflict:
            raise ValueError("archive_source_unavailable")
        runtime._register_archive_source(recording_id, snapshot.to_dict())
        current_job = runtime._archive_job_binding()
        if canonical(current_job.to_payload()) != canonical(job.to_payload()):
            raise ValueError("archive_model_changed")
        frozen = {
            "version": 1,
            "recording_id": recording_id,
            "intent_id": intent_id,
            "kind": _SUMMARY_KIND,
            "snapshot": snapshot.to_dict(),
            "job": job.to_payload(),
            "component_template": runtime.component_template_snapshot(),
            "timeout": 120.0,
            "user_initiated": True,
            "archive_permit": {
                "identity": permit.identity,
                "address": permit.address,
                "generation": permit.generation,
            },
            "context_size": context_budget,
            "summary_admission": admission_ref,
        }
        raw = canonical(frozen)
        status = runtime._register_archive_job_intent(
            recording_id, intent_id, raw, permit
        )
        return status
    finally:
        with runtime._archive_jobs_lock:
            if not any(
                job.get("permit") is permit for job in runtime._archive_jobs.values()
            ):
                permit.release()


class _TrackedOwner:
    """Create the usual killable summary child and expose it to archive cancel."""

    def __init__(self, runtime, intent_id, archive_job):
        self.runtime = runtime
        self.intent_id = intent_id
        self.archive_job = archive_job
        self.owner_id = runtime.component_processing_owner.owner_id

    def create_backend(self, job, context_size):
        from scarecrow.archive_model_worker import ChildGgufBackend

        return ChildGgufBackend(
            job,
            context_size,
            child_factory=self._create_child,
        )

    def _create_child(self, job, context_size):
        runtime = self.runtime
        with runtime._archive_jobs_lock:
            self.archive_job["permit"].check_current()
            if self.archive_job["cancel"].is_set() or runtime._archive_start_pending:
                raise InterruptedError("archive_cancelled")
            child = runtime._archive_model_child_factory(job, context_size)
            runtime._archive_model_child = child
            self.archive_job["child"] = child
            return child


def run_archive_summary_regeneration(runtime, intent_id, frozen, archive_job):
    """Generate and select through the same immutable owner and selection helpers."""
    from scarecrow.summarizer.generation import _journal, _select

    admission = load_admission(
        runtime.document_store,
        frozen["recording_id"],
        frozen["summary_admission"],
    )
    admission_value = admission.to_dict()
    if (
        admission_value["recording_id"] != frozen["recording_id"]
        or canonical(admission_value["snapshot"])
        != canonical(compact_snapshot(frozen["snapshot"]))
        or canonical(admission_value["job"]) != canonical(frozen["job"])
    ):
        raise ValueError("summary_admission_identity_changed")
    owner = _TrackedOwner(runtime, intent_id, archive_job)
    outcome = generate_summary_version(
        runtime.document_store,
        admission,
        owner=owner,
        select=False,
        progress=lambda message: runtime.emit_status("Summary regeneration " + message),
    )
    if outcome.code != "ok" or outcome.version is None:
        raise ValueError(outcome.code or "summary_generation_failed")
    runtime._archive_guards(frozen)
    with runtime._archive_jobs_lock:
        archive_job["permit"].check_current()
        if archive_job["cancel"].is_set() or runtime._archive_start_pending:
            raise InterruptedError("archive_cancelled")
        current = runtime.document_store.snapshot_for_job(
            frozen["recording_id"], frozen["snapshot"]["revision"]
        )
        if canonical(current.to_dict()) != canonical(frozen["snapshot"]):
            raise ValueError("archive_source_changed")
        session = runtime.document_store.validate_address(frozen["recording_id"])
        selected = _select(
            runtime.document_store,
            admission_value,
            outcome.version,
            _journal(session, admission_value["admission_id"]),
        )
        if selected.selection != "selected" or selected.code != "ok":
            raise ValueError("summary_selection_rejected")
        result = {
            "version_id": outcome.version.version_id,
            "manifest_digest": digest(outcome.version.manifest_json),
            "summary_digest": digest(outcome.version.summary_bytes),
            "selection": selected.selection,
            "input_digest": frozen["snapshot"]["input_digest"],
        }
        frozen["summary_result"] = result
        result_text = canonical(result).decode("utf-8")
        publish_summary_regeneration_result(
            runtime, frozen, archive_job["raw"], result_text
        )
        archive_job.update(state="completed", error=None)


def publish_summary_regeneration_result(runtime, frozen, raw, text):
    """Persist the completed job receipt under the shared archive publication lock."""
    store = runtime.document_store
    address = frozen["recording_id"]
    book = getattr(runtime.capture, "_address_book", None)
    permit = book.admission(address) if book is not None else contextlib.nullcontext()
    with permit as resolution:
        if book is not None and resolution.status != "current":
            raise ValueError("archive_permit_changed")
        with store.session_lock(address), store._publish():
            archive_job = runtime._archive_jobs[frozen["intent_id"]]
            archive_job["permit"].check_current()
            atomic_json(
                runtime._archive_directory(address, frozen["intent_id"])
                / "result.json",
                {
                    "intent_digest": digest(raw),
                    "kind": frozen["kind"],
                    "source_revision": frozen["snapshot"]["revision"],
                    "projection_digest": frozen["snapshot"]["projection_digest"],
                    "summary": frozen["summary_result"],
                    "text": text,
                },
            )
