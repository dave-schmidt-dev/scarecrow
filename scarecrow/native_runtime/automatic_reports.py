"""Durable automatic-report scheduling and restart recovery."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
from pathlib import Path

from scarecrow.recording_export.storage import _regular
from scarecrow.recording_identity import automatic_report_intent_id
from scarecrow.report_templates.jobs import (
    SYSTEM,
    freeze_template,
    read_session_automatic_report,
    verify_and_reconcile_report,
)
from scarecrow.report_templates.schema import load_templates, template_digest
from scarecrow.session_layout import ARCHIVE_JOBS
from scarecrow.summarizer.requests import digest, safe_id

log = logging.getLogger(__name__)
_AUTO_STATUS_NAME = "status.json"
_AUTO_STATUS_LOCK = ".status.lock"


def _digest(value):
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise ValueError("invalid_report_digest")


def _automatic_report_intent_id(recording_id: str) -> str:
    """Keep the established runtime helper as an alias for the shared rule."""
    return automatic_report_intent_id(recording_id)


def _automatic_status_directory(runtime, recording_id: str, intent_id: str) -> Path:
    return runtime._archive_directory(recording_id, intent_id)


def _read_automatic_status(directory: Path) -> dict | None:
    """Read one bounded automatic-report status without following links."""
    if not directory.exists():
        return None
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        raw = _regular(parent, _AUTO_STATUS_NAME, 16384)
    except FileNotFoundError:
        return None
    finally:
        os.close(parent)
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("kind") != "report"
        or value.get("automatic") is not True
    ):
        raise ValueError("automatic_report_status_corrupt")
    return value


def _update_automatic_status(
    runtime,
    recording_id: str,
    intent_id: str,
    *,
    state: str | None = None,
    error: str | None = None,
    intent_digest: str | None = None,
    speaker_completed: bool | None = None,
    revision: int | None = None,
    source_sha256: str | None = None,
) -> dict:
    """Serialize read-modify-write updates to the small durable status journal."""
    directory = _automatic_status_directory(runtime, recording_id, intent_id)
    return _update_status_directory(
        directory,
        recording_id,
        intent_id,
        state=state,
        error=error,
        intent_digest=intent_digest,
        speaker_completed=speaker_completed,
        revision=revision,
        source_sha256=source_sha256,
    )


def _update_status_directory(
    directory: Path,
    recording_id: str,
    intent_id: str,
    *,
    state: str | None = None,
    error: str | None = None,
    intent_digest: str | None = None,
    speaker_completed: bool | None = None,
    revision: int | None = None,
    source_sha256: str | None = None,
) -> dict:
    """Write one auto-report status beside its frozen intent."""
    from .summary_admission import atomic_json

    if directory.is_symlink():
        raise ValueError("automatic_report_namespace_symlink")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock_fd = os.open(
        directory / _AUTO_STATUS_LOCK,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError("automatic_report_status_lock_invalid")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        value = _read_automatic_status(directory) or {
            "schema_version": 1,
            "recording_id": recording_id,
            "intent_id": intent_id,
            "intent_digest": None,
            "kind": "report",
            "automatic": True,
            "state": "admitted",
            "error": None,
            "speaker_publication_completed": None,
            "speaker_publication_revision": None,
            "speaker_publication_source_sha256": None,
        }
        if (
            value.get("recording_id") != recording_id
            or value.get("intent_id") != intent_id
        ):
            raise ValueError("automatic_report_status_identity")
        if state is not None:
            value["state"] = state
            value["error"] = error
        if intent_digest is not None:
            _digest(intent_digest)
            value["intent_digest"] = intent_digest
        if speaker_completed is not None:
            if type(speaker_completed) is not bool:
                raise ValueError("invalid_speaker_publication_status")
            value["speaker_publication_completed"] = speaker_completed
            value["speaker_publication_revision"] = revision
            value["speaker_publication_source_sha256"] = source_sha256
        atomic_json(directory / _AUTO_STATUS_NAME, value)
        return value
    finally:
        os.close(lock_fd)


def persist_auto_speaker_publication(session: Path, store, completed: bool) -> bool:
    """Persist the speaker gate for an already admitted automatic report."""
    if type(completed) is not bool:
        raise ValueError("invalid_speaker_publication_status")
    recording_id = Path(session).name
    intent_id = _automatic_report_intent_id(recording_id)
    directory = ARCHIVE_JOBS.at(Path(session)) / intent_id
    from scarecrow.automatic_report_index import (
        read_pending_automatic_report,
        register_pending_automatic_report,
        update_pending_automatic_report_publication,
    )

    index_entry = read_pending_automatic_report(store.recordings_root, recording_id)
    intent_exists = (directory / "intent.json").exists()
    status_exists = (directory / _AUTO_STATUS_NAME).exists()
    if index_entry is None and not intent_exists and not status_exists:
        enabled, template_id = read_session_automatic_report(Path(session))
        if not enabled:
            return True
        register_pending_automatic_report(
            store.recordings_root, recording_id, template_id
        )
    document = store.load_document(recording_id)
    update_pending_automatic_report_publication(
        store.recordings_root,
        recording_id,
        completed=completed,
        revision=document.revision,
        source_sha256=document.source_sha256,
    )
    if not directory.exists() and not intent_exists:
        return True
    try:
        current = _read_automatic_status(directory)
    except FileNotFoundError:
        current = None
    if current is None and not intent_exists:
        return True
    _update_status_directory(
        directory,
        recording_id,
        intent_id,
        speaker_completed=completed,
        revision=document.revision,
        source_sha256=document.source_sha256,
    )
    return True


def persist_current_automatic_report_status(runtime, intent_id: str) -> None:
    """Persist one live automatic job's current state after every transition."""
    with runtime._archive_jobs_lock:
        job = runtime._archive_jobs.get(intent_id)
        if job is None:
            return
        frozen = json.loads(job["raw"])
        if frozen.get("automatic") is not True:
            return
        state, error, raw = job["state"], job["error"], job["raw"]
    _update_automatic_status(
        runtime,
        frozen["recording_id"],
        intent_id,
        state=state,
        error=error,
        intent_digest=digest(raw),
    )
    if state in {"completed", "failed", "cancelled"}:
        from scarecrow.automatic_report_index import remove_pending_automatic_report

        remove_pending_automatic_report(
            runtime.document_store.recordings_root, frozen["recording_id"]
        )


def _speaker_publication_is_current(runtime, recording_id: str, status: dict) -> bool:
    """Require a positive durable signal for this exact corrected recording."""
    if status.get("speaker_publication_completed") is not True:
        return False
    try:
        document = runtime.document_store.load_document(recording_id)
    except Exception:
        return False
    return (
        status.get("speaker_publication_revision") == document.revision
        and status.get("speaker_publication_source_sha256") == document.source_sha256
    )


def _verify_report_bundle_for_recording(runtime, recording_id, session, report_id):
    """Verify a report bundle against its durable frozen archive intent."""
    reports_fd = bundle_fd = intent_fd = None
    try:
        reports_fd = os.open(
            Path(session) / "reports", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        )
        bundle_fd = os.open(
            report_id, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=reports_fd
        )
        manifest = json.loads(_regular(bundle_fd, "manifest.json", 8192))
        if not isinstance(manifest, dict):
            raise ValueError("report_artifact_changed")
        intent_id = safe_id(manifest.get("intent_id"))
        intent_dir = runtime._archive_directory(recording_id, intent_id)
        intent_fd = os.open(intent_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        raw = _regular(intent_fd, "intent.json", 8 * 1024 * 1024)
        frozen = json.loads(raw)
        if not isinstance(frozen, dict):
            raise ValueError("report_artifact_changed")
        receipt = verify_and_reconcile_report(
            Path(session),
            report_id,
            expected_frozen=frozen,
            expected_intent_digest=digest(raw),
        )
        result = json.loads(_regular(intent_fd, "result.json", 16384))
        if (
            not isinstance(result, dict)
            or result.get("intent_digest") != digest(raw)
            or result.get("kind") != "report"
            or result.get("source_revision") != frozen["snapshot"]["revision"]
            or result.get("projection_digest")
            != frozen["snapshot"]["projection_digest"]
            or result.get("report") != receipt
        ):
            raise ValueError("report_artifact_changed")
        return receipt
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as exc:
        if str(exc) == "report_artifact_changed":
            raise
        raise ValueError("report_artifact_changed") from exc
    finally:
        for fd in (intent_fd, bundle_fd, reports_fd):
            if fd is not None:
                os.close(fd)


def report_status_for_recording(runtime, recording_id: str):
    """Find and return report status for a recording, reconciling existing artifacts."""
    from .automatic_report_recovery import _recover_automatic_report
    from .report_jobs import report_status

    safe_recording_id = safe_id(recording_id)
    automatic_intent = _automatic_report_intent_id(safe_recording_id)
    manual_intent = None
    with runtime._archive_jobs_lock:
        matching_intent = (
            automatic_intent if automatic_intent in runtime._archive_jobs else None
        )
        for i_id, job in runtime._archive_jobs.items():
            if matching_intent is not None:
                break
            frozen = json.loads(job["raw"])
            if (
                frozen.get("recording_id") == safe_recording_id
                and frozen.get("kind") == "report"
            ):
                manual_intent = i_id
                break
    if matching_intent == automatic_intent:
        return report_status(runtime, matching_intent)

    try:
        session = runtime.document_store.validate_address(safe_recording_id)
    except Exception:
        return {
            "schema_version": 1,
            "recording_id": safe_recording_id,
            "intent_id": None,
            "intent_digest": None,
            "kind": "report",
            "state": "none",
            "error": None,
            "artifact": None,
            "needs_regeneration": False,
        }

    try:
        automatic_directory = _automatic_status_directory(
            runtime, safe_recording_id, automatic_intent
        )
        persisted = _read_automatic_status(automatic_directory)
        intent_path = automatic_directory / "intent.json"
        if intent_path.exists():
            return _recover_automatic_report(
                runtime, safe_recording_id, automatic_intent, automatic_directory
            )
        if persisted is not None and persisted.get("state") != "completed":
            return {
                key: persisted.get(key)
                for key in (
                    "schema_version",
                    "recording_id",
                    "intent_id",
                    "intent_digest",
                    "kind",
                    "state",
                    "error",
                )
            } | {"artifact": None, "needs_regeneration": False}
    except FileNotFoundError:
        pass
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        log.exception(
            "Could not read automatic report status for %s", safe_recording_id
        )
        return {
            "schema_version": 1,
            "recording_id": safe_recording_id,
            "intent_id": automatic_intent,
            "intent_digest": None,
            "kind": "report",
            "state": "failed",
            "error": "automatic_report_status_corrupt",
            "artifact": None,
            "needs_regeneration": False,
        }

    from scarecrow.automatic_report_index import read_pending_automatic_report

    pending = read_pending_automatic_report(
        runtime.document_store.recordings_root, safe_recording_id
    )
    if pending is not None:
        publication_ready = _speaker_publication_is_current(
            runtime, safe_recording_id, pending
        )
        try:
            from scarecrow.recording_live_publication import active_marker_present

            is_active = active_marker_present(session)
        except OSError:
            is_active = True
        if is_active:
            state, error = "deferred", "recording_recovery_pending"
        elif publication_ready:
            state, error = "admitted", None
        else:
            state, error = "deferred", "speaker_publication_unproven"
        return {
            "schema_version": 1,
            "recording_id": safe_recording_id,
            "intent_id": automatic_intent,
            "intent_digest": None,
            "kind": "report",
            "state": state,
            "error": error,
            "artifact": None,
            "needs_regeneration": False,
        }

    if manual_intent is not None:
        return report_status(runtime, manual_intent)

    reports_dir = Path(session) / "reports"
    if reports_dir.is_dir() and not reports_dir.is_symlink():
        for entry in sorted(reports_dir.iterdir()):
            if (
                entry.is_dir()
                and not entry.is_symlink()
                and not entry.name.startswith(".")
            ):
                try:
                    receipt = _verify_report_bundle_for_recording(
                        runtime, safe_recording_id, session, entry.name
                    )
                    needs_regeneration = False
                    try:
                        runtime._archive_job_binding(safe_recording_id, "report")
                        root = runtime.document_store.recordings_root
                        templates = load_templates(root)
                        current_template = next(
                            (
                                t
                                for t in templates
                                if template_digest(t) == receipt.get("template_digest")
                            ),
                            None,
                        )
                        if current_template is None:
                            needs_regeneration = True
                    except Exception:
                        needs_regeneration = True
                    return {
                        "schema_version": 1,
                        "recording_id": safe_recording_id,
                        "intent_id": receipt.get("intent_id"),
                        "intent_digest": receipt.get("intent_digest"),
                        "kind": "report",
                        "state": "completed",
                        "error": None,
                        "artifact": receipt,
                        "needs_regeneration": needs_regeneration,
                    }
                except ValueError:
                    return {
                        "schema_version": 1,
                        "recording_id": safe_recording_id,
                        "intent_id": None,
                        "intent_digest": None,
                        "kind": "report",
                        "state": "failed",
                        "error": "report_artifact_changed",
                        "artifact": None,
                        "needs_regeneration": False,
                    }

    return {
        "schema_version": 1,
        "recording_id": safe_recording_id,
        "intent_id": None,
        "intent_digest": None,
        "kind": "report",
        "state": "none",
        "error": None,
        "artifact": None,
        "needs_regeneration": False,
    }


def maybe_schedule_automatic_report(
    runtime,
    recording_address: str,
    *,
    processing_skipped: bool = False,
    summary_skipped: bool = False,
    speaker_publication_completed: bool = False,
) -> str | None:
    """Schedule local automatic report on postprocessing completion."""
    from .report_jobs import report_status

    intent_id = None
    try:
        session = runtime.document_store.validate_address(recording_address)
        intent_id = _automatic_report_intent_id(recording_address)
        opt_in, template_id = read_session_automatic_report(session)
        if not opt_in:
            from scarecrow.automatic_report_index import (
                remove_pending_automatic_report,
            )

            remove_pending_automatic_report(
                runtime.document_store.recordings_root, recording_address
            )
            return None
        from scarecrow.automatic_report_index import (
            read_pending_automatic_report,
            register_pending_automatic_report,
            remove_pending_automatic_report,
            update_pending_automatic_report_publication,
        )

        pending = read_pending_automatic_report(
            runtime.document_store.recordings_root, recording_address
        )
        if pending is None:
            pending = register_pending_automatic_report(
                runtime.document_store.recordings_root,
                recording_address,
                template_id,
            )
        elif pending["template_id"] != template_id:
            raise ValueError("automatic_report_index_template_changed")
        templates = load_templates(runtime.document_store.recordings_root)
        template = next(
            (t for t in templates if t["id"] == (template_id or "meeting-report")), None
        )
        if template is None:
            _update_automatic_status(
                runtime,
                recording_address,
                intent_id,
                state="failed",
                error="automatic_report_template_unavailable",
            )
            remove_pending_automatic_report(
                runtime.document_store.recordings_root, recording_address
            )
            return intent_id
        if type(speaker_publication_completed) is not bool:
            raise ValueError("speaker publication result must be boolean")

        doc = runtime.document_store.load_document(recording_address)
        publication_ready = _speaker_publication_is_current(
            runtime, recording_address, pending
        )
        if speaker_publication_completed or not publication_ready:
            update_pending_automatic_report_publication(
                runtime.document_store.recordings_root,
                recording_address,
                completed=speaker_publication_completed,
                revision=doc.revision,
                source_sha256=doc.source_sha256,
            )
            pending = (
                read_pending_automatic_report(
                    runtime.document_store.recordings_root, recording_address
                )
                or pending
            )
            publication_ready = _speaker_publication_is_current(
                runtime, recording_address, pending
            )
        speaker_ready = speaker_publication_completed or publication_ready

        with runtime._archive_jobs_lock:
            existing = runtime._archive_jobs.get(intent_id)
            existing_state = existing.get("state") if existing is not None else None
            existing_error = existing.get("error") if existing is not None else None
        if existing is not None:
            persisted = (
                _read_automatic_status(
                    _automatic_status_directory(runtime, recording_address, intent_id)
                )
                or {}
            )
            if speaker_ready:
                _update_automatic_status(
                    runtime,
                    recording_address,
                    intent_id,
                    speaker_completed=True,
                    revision=doc.revision,
                    source_sha256=doc.source_sha256,
                )
            speaker_ready = speaker_ready or _speaker_publication_is_current(
                runtime, recording_address, persisted
            )
            if (
                existing_state == "deferred"
                and existing_error == "speaker_publication_unproven"
                and speaker_ready
            ):
                with runtime._archive_jobs_lock:
                    existing.update(state="admitted", error=None)
                existing_state, existing_error = "admitted", None
            if (
                existing_state in {"admitted", "deferred"}
                and existing_error != "speaker_publication_unproven"
                and runtime._archive_lane_available()
            ):
                runtime.start_archive_job(intent_id)
            return intent_id

        snapshot = runtime.document_store.snapshot_for_job(
            recording_address, doc.revision
        )
        runtime.admit_archive_job(
            recording_id=recording_address,
            expected_revision=doc.revision,
            intent_id=intent_id,
            kind="report",
            system=SYSTEM,
            template=freeze_template(template, goal="", cadence=None),
            user_initiated=False,
            automatic=True,
            expected_source_sha256=snapshot["source_digest"],
            expected_projection_digest=snapshot.projection_digest,
        )
        digest_value = runtime.archive_job_status(intent_id)["intent_digest"]
        _update_automatic_status(
            runtime,
            recording_address,
            intent_id,
            intent_digest=digest_value,
            speaker_completed=speaker_ready,
            revision=doc.revision,
            source_sha256=doc.source_sha256,
        )
        if not speaker_ready:
            with runtime._archive_jobs_lock:
                job = runtime._archive_jobs.get(intent_id)
                if job:
                    job["state"] = "deferred"
                    job["error"] = "speaker_publication_unproven"
            _update_automatic_status(
                runtime,
                recording_address,
                intent_id,
                state="deferred",
                error="speaker_publication_unproven",
            )
        else:
            runtime.start_archive_job(intent_id)
        report_status(runtime, intent_id)
        return intent_id
    except Exception as exc:
        log.exception("Could not schedule automatic report for %s", recording_address)
        if intent_id is not None:
            try:
                if intent_id not in runtime._archive_jobs:
                    detail = str(exc)
                    if detail == "archive_intent_capacity":
                        _update_automatic_status(
                            runtime,
                            recording_address,
                            intent_id,
                            state="deferred",
                            error="automatic_report_queue_full",
                        )
                        return intent_id
                    error = "automatic_report_schedule_failed"
                    if detail == "qualified_existing_local_owner_required":
                        error = detail
                    _update_automatic_status(
                        runtime,
                        recording_address,
                        intent_id,
                        state="failed",
                        error=error,
                    )
                    from scarecrow.automatic_report_index import (
                        remove_pending_automatic_report,
                    )

                    remove_pending_automatic_report(
                        runtime.document_store.recordings_root, recording_address
                    )
                return intent_id
            except Exception:
                log.exception("Could not persist automatic report failure status")
        return None
