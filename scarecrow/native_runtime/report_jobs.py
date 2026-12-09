"""Explicit report service over the coordinator's existing archive model owner."""

from __future__ import annotations

import json
import logging
import os

from scarecrow.recording_document import DocumentConflictError, RecordingDocumentError
from scarecrow.recording_export.render import canonical, sha256
from scarecrow.recording_export.storage import _regular
from scarecrow.recording_identity import recording_id_from_intent_id
from scarecrow.report_templates.jobs import (
    SYSTEM,
    freeze_template,
    validate_frozen,
)
from scarecrow.report_templates.schema import load_templates, template_digest
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeResponse
from scarecrow.summarizer.requests import safe_id

from .archive_requests import record_failure
from .automatic_reports import (
    _update_automatic_status,
    maybe_schedule_automatic_report,  # noqa: F401 - runtime scheduling import path
    report_status_for_recording,
)

log = logging.getLogger(__name__)

REPORT_COMMANDS = frozenset(
    {
        "recording_report_templates",
        "recording_report_submit",
        "recording_report_status",
        "recording_report_cancel",
    }
)


def _fields(payload, required):
    if not isinstance(payload, dict) or set(payload) != set(required):
        raise ValueError("invalid_report_fields")
    for key, expected in required.items():
        if type(payload[key]) is not expected:
            raise ValueError("invalid_report_type")


def _digest(value):
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise ValueError("invalid_report_digest")


def evaluate_needs_regeneration(runtime, frozen):
    """Compare a frozen report's model and template bindings with current ones."""
    try:
        current_job = runtime._archive_job_binding(frozen["recording_id"], "report")
        if canonical(current_job.to_payload()) != canonical(frozen["job"]):
            return True
        templates = load_templates(runtime.document_store.recordings_root)
        definition = frozen["template"]["definition"]
        current_template = next(
            (t for t in templates if t["id"] == definition["id"]), None
        )
        return current_template is None or template_digest(
            current_template
        ) != template_digest(definition)
    except Exception:
        return True


def report_status(runtime, intent_id):
    """Read only a correlated execution receipt and its immutable report manifest."""
    try:
        status = runtime.archive_job_status(safe_id(intent_id))
    except KeyError:
        if isinstance(intent_id, str) and intent_id.startswith("auto-report-"):
            return report_status_for_recording(
                runtime, recording_id_from_intent_id(intent_id)
            )
        raise
    with runtime._archive_jobs_lock:
        job = runtime._archive_jobs[intent_id]
        frozen = json.loads(job["raw"])
        validate_frozen(frozen["template"])
        if frozen["kind"] != "report":
            raise ValueError("report_intent_required")
        result = {
            key: status[key]
            for key in ("intent_id", "intent_digest", "kind", "state", "error")
        }
        result.update(
            schema_version=1,
            recording_id=frozen["recording_id"],
            artifact=None,
        )
        if status["state"] == "completed":
            path = (
                runtime._archive_directory(frozen["recording_id"], intent_id)
                / "result.json"
            )
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                execution = json.loads(_regular(parent, "result.json", 16384))
            finally:
                os.close(parent)
            if not isinstance(execution, dict):
                raise ValueError("report_receipt_identity")
            receipt = execution.get("report")
            if (
                not isinstance(receipt, dict)
                or execution.get("intent_digest") != status["intent_digest"]
                or execution.get("kind") != "report"
                or execution.get("source_revision") != frozen["snapshot"]["revision"]
                or execution.get("projection_digest")
                != frozen["snapshot"]["projection_digest"]
                or receipt.get("intent_digest") != status["intent_digest"]
            ):
                raise ValueError("report_receipt_identity")
            report_id = receipt["report_id"]
            _digest(report_id)
            if (
                receipt["relative_path"] != f"reports/{report_id}/report.md"
                or execution.get("report") != receipt
            ):
                raise ValueError("report_receipt_path")
            session = runtime.document_store.validate_address(frozen["recording_id"])
            from scarecrow.report_templates.jobs import verify_and_reconcile_report

            verified = verify_and_reconcile_report(
                session,
                report_id,
                expected_frozen=frozen,
                expected_intent_digest=status["intent_digest"],
            )
            if verified != receipt:
                raise ValueError("report_receipt_identity")
            session_fd = os.open(session, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            root = bundle = None
            try:
                root = os.open(
                    "reports",
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=session_fd,
                )
                bundle = os.open(
                    report_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root
                )
                manifest = json.loads(_regular(bundle, "manifest.json", 8192))
                content = _regular(bundle, "report.md", 262144)
                if (
                    canonical(manifest) != canonical(receipt)
                    or len(content) != receipt["byte_count"]
                    or sha256(content) != receipt["sha256"]
                ):
                    raise ValueError("report_artifact_changed")
            finally:
                for fd in (bundle, root, session_fd):
                    if fd is not None:
                        os.close(fd)
            result["artifact"] = receipt
        result["needs_regeneration"] = evaluate_needs_regeneration(runtime, frozen)
        if frozen.get("automatic") is True:
            _update_automatic_status(
                runtime,
                frozen["recording_id"],
                intent_id,
                state=status["state"],
                error=status["error"],
                intent_digest=status["intent_digest"],
            )
        return result


def submit_report(runtime, p):
    """Freeze template/edited input, then request the existing processing lane."""
    if (
        not isinstance(p, dict)
        or "cadence" not in p
        or (p["cadence"] is not None and type(p["cadence"]) is not str)
    ):
        raise ValueError("invalid_report_cadence")
    _fields(
        {k: v for k, v in p.items() if k != "cadence"},
        {
            "recording_id": str,
            "expected_revision": int,
            "expected_source_sha256": str,
            "expected_projection_digest": str,
            "intent_id": str,
            "template_id": str,
            "goal": str,
            "user_initiated": bool,
        },
    )
    if p["user_initiated"] is not True:
        raise ValueError("explicit_report_request_required")
    _digest(p["expected_source_sha256"])
    _digest(p["expected_projection_digest"])
    snapshot = runtime.document_store.snapshot_for_job(
        p["recording_id"], p["expected_revision"]
    )
    if (
        snapshot["source_digest"] != p["expected_source_sha256"]
        or snapshot.projection_digest != p["expected_projection_digest"]
    ):
        raise DocumentConflictError("report_source_changed")
    templates = load_templates(runtime.document_store.recordings_root)
    template = next(
        (value for value in templates if value["id"] == p["template_id"]), None
    )
    if template is None:
        raise ValueError("unknown_report_template")
    runtime.admit_archive_job(
        recording_id=p["recording_id"],
        expected_revision=p["expected_revision"],
        intent_id=safe_id(p["intent_id"]),
        kind="report",
        system=SYSTEM,
        template=freeze_template(template, goal=p["goal"], cadence=p["cadence"]),
        user_initiated=True,
        expected_source_sha256=p["expected_source_sha256"],
        expected_projection_digest=p["expected_projection_digest"],
    )
    runtime.start_archive_job(p["intent_id"])
    return report_status(runtime, p["intent_id"])


def dispatch_report_command(runtime, command):
    """Never infer in a bridge handler; all model work stays with the owner."""
    try:
        if runtime._archive_shutting_down:
            raise ValueError("report_service_closed")
        name, p = command.name.value, command.payload
        if name == "recording_report_templates":
            _fields(p, {})
            result = {
                "schema_version": 1,
                "templates": load_templates(runtime.document_store.recordings_root),
            }
        elif name == "recording_report_submit":
            result = submit_report(runtime, p)
        elif name == "recording_report_cancel":
            _fields(p, {"intent_id": str})
            report_status(runtime, p["intent_id"])
            with runtime._archive_jobs_lock:
                job = runtime._archive_jobs.get(p["intent_id"])
                if job:
                    job["user_cancelled"] = True
            runtime.cancel_archive_job(p["intent_id"])
            result = report_status(runtime, p["intent_id"])
        else:
            if "intent_id" in p:
                _fields(p, {"intent_id": str})
                result = report_status(runtime, p["intent_id"])
            elif "recording_id" in p:
                _fields(p, {"recording_id": str})
                result = report_status_for_recording(runtime, p["recording_id"])
            else:
                raise ValueError("invalid_report_status_request")
        if len(canonical(result)) > 65536:
            raise ValueError("report_response_capacity")
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=result,
            command=command.name.value,
        )
    except (ValueError, TypeError, KeyError, OSError, RecordingDocumentError) as exc:
        code = (
            RuntimeErrorCode.STALE
            if isinstance(exc, DocumentConflictError)
            else RuntimeErrorCode.INVALID_COMMAND
        )
        return RuntimeResponse(
            command.request_id,
            False,
            runtime.state,
            error_code=code,
            error=record_failure(exc, "report_request_rejected", "command", "report"),
            command=command.name.value,
        )
