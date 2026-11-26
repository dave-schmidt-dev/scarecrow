"""Restart recovery for durable automatic report intents."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from scarecrow.automatic_report_index import (
    DEFAULT_INDEX_PAGE_SIZE,
    list_pending_automatic_report_page,
    read_pending_automatic_report_entry,
    remove_pending_automatic_report,
)
from scarecrow.recording_export.storage import _regular
from scarecrow.recording_live_publication import active_marker_present
from scarecrow.report_templates.jobs import validate_frozen

from .automatic_reports import (
    _automatic_report_intent_id,
    _read_automatic_status,
    _speaker_publication_is_current,
    _update_automatic_status,
)

log = logging.getLogger(__name__)
_MAX_ARCHIVE_JOBS = 16


def _archive_job_capacity_available(runtime) -> bool:
    """Match archive admission's fixed capacity without attempting an enqueue."""
    with runtime._archive_jobs_lock:
        if len(runtime._archive_jobs) < _MAX_ARCHIVE_JOBS:
            return True
        for job in runtime._archive_jobs.values():
            frozen = json.loads(job["raw"])
            worker = job.get("worker")
            if (
                frozen.get("automatic") is True
                and job.get("state") in {"completed", "failed", "cancelled"}
                and (worker is None or not worker.is_alive())
                and job.get("reaped")
            ):
                return True
    return False


def _retry_released_speaker_publication(runtime, recording_id, pending):
    """Use the existing journal retry before recovering an unproven report."""
    from .automatic_reports import _speaker_publication_is_current

    if _speaker_publication_is_current(runtime, recording_id, pending):
        return pending
    refresh = getattr(runtime, "speaker_summary_refresh", None)
    recover = getattr(refresh, "recover_pending_release", None)
    if callable(recover):
        recover(recording_id)
    from scarecrow.automatic_report_index import read_pending_automatic_report

    return (
        read_pending_automatic_report(
            runtime.document_store.recordings_root, recording_id
        )
        or pending
    )


def _automatic_report_frozen(
    runtime, recording_id: str, intent_id: str, directory: Path
):
    """Load a persisted auto intent through bounded no-follow file access."""
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        raw = _regular(parent, "intent.json", 8 * 1024 * 1024)
    finally:
        os.close(parent)
    frozen = json.loads(raw)
    if (
        not isinstance(frozen, dict)
        or frozen.get("recording_id") != recording_id
        or frozen.get("intent_id") != intent_id
        or frozen.get("kind") != "report"
        or frozen.get("automatic") is not True
    ):
        raise ValueError("automatic_report_intent_identity")
    validate_frozen(frozen["template"])
    return raw, frozen


def _recover_automatic_report(
    runtime, recording_id: str, intent_id: str, directory: Path
):
    from .report_jobs import report_status

    """Re-register and, when safe, resume one immutable automatic report."""
    raw, _frozen = _automatic_report_frozen(runtime, recording_id, intent_id, directory)
    persisted = _read_automatic_status(directory) or {}
    try:
        permit = runtime.document_store.trash_fence.acquire(recording_id)
        runtime._register_archive_job_intent(recording_id, intent_id, raw, permit)
    except Exception:
        with runtime._archive_jobs_lock:
            job = runtime._archive_jobs.get(intent_id)
            if job is not None:
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
        raise

    with runtime._archive_jobs_lock:
        job = runtime._archive_jobs[intent_id]
        if job["state"] not in {"completed", "failed", "cancelled"}:
            prior_state = persisted.get("state")
            prior_error = persisted.get("error")
            session = runtime.document_store.validate_address(recording_id)
            marker_present = active_marker_present(session)
            if prior_state in {"failed", "cancelled"}:
                job.update(state=prior_state, error=prior_error)
            elif not _speaker_publication_is_current(runtime, recording_id, persisted):
                job.update(state="deferred", error="speaker_publication_unproven")
            elif prior_state == "running":
                job.update(state="deferred", error="archive_interrupted")
            elif prior_state == "deferred":
                if prior_error == "recording_recovery_pending" and not marker_present:
                    job.update(state="admitted", error=None)
                else:
                    job.update(state="deferred", error=prior_error)
            else:
                job.update(state="admitted", error=None)
            if (
                job["state"] == "deferred"
                and job.get("error") == "speaker_publication_unproven"
                and _speaker_publication_is_current(runtime, recording_id, persisted)
            ):
                job.update(state="admitted", error=None)
            if job["state"] not in {"admitted", "deferred"}:
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
            elif marker_present:
                job.update(state="deferred", error="recording_recovery_pending")
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
        elif job["state"] in {"failed", "cancelled"}:
            held = job.pop("permit", None)
            if held is not None:
                held.release()

    state = runtime.archive_job_status(intent_id)
    _update_automatic_status(
        runtime,
        recording_id,
        intent_id,
        state=state["state"],
        error=state["error"],
        intent_digest=state["intent_digest"],
    )
    if (
        state["state"] in {"admitted", "deferred"}
        and state["error"] != "speaker_publication_unproven"
        and state["error"] != "recording_recovery_pending"
        and runtime._archive_lane_available()
    ):
        runtime.start_archive_job(intent_id)
    return report_status(runtime, intent_id)


def _scan_automatic_reports_on_startup(runtime) -> int:
    """Recover bounded pages from the explicit opt-in index, never the library."""
    recovered = 0
    cursor = getattr(runtime, "_automatic_report_recovery_cursor", None)
    wrapped = cursor is None
    root = runtime.document_store.recordings_root
    while runtime.accepting and runtime._archive_lane_available():
        try:
            names, next_cursor = list_pending_automatic_report_page(
                root, after=cursor, limit=DEFAULT_INDEX_PAGE_SIZE
            )
        except Exception:
            log.exception("Could not read automatic report pending index")
            return recovered
        if not names:
            if cursor is not None and not wrapped:
                cursor = None
                runtime._automatic_report_recovery_cursor = None
                wrapped = True
                continue
            break
        for name in names:
            if not runtime.accepting or not runtime._archive_lane_available():
                runtime._automatic_report_recovery_cursor = cursor
                return recovered
            previous_cursor = cursor
            try:
                pending = read_pending_automatic_report_entry(root, name)
                cursor = name
                runtime._automatic_report_recovery_cursor = cursor
                if pending is None:
                    continue
                recording_id = pending["recording_id"]
                try:
                    session = runtime.document_store.validate_address(recording_id)
                except Exception:
                    remove_pending_automatic_report(root, recording_id)
                    continue
                from scarecrow.report_templates.jobs import (
                    read_session_automatic_report,
                )

                enabled, template_id = read_session_automatic_report(session)
                if not enabled:
                    remove_pending_automatic_report(root, recording_id)
                    continue
                if template_id != pending["template_id"]:
                    _update_automatic_status(
                        runtime,
                        recording_id,
                        _automatic_report_intent_id(recording_id),
                        state="failed",
                        error="automatic_report_index_template_changed",
                    )
                    remove_pending_automatic_report(root, recording_id)
                    continue
                if active_marker_present(session):
                    continue
                pending = _retry_released_speaker_publication(
                    runtime, recording_id, pending
                )
                intent_id = _automatic_report_intent_id(recording_id)
                directory = runtime._archive_directory(recording_id, intent_id)
                intent = directory / "intent.json"
                if intent.exists() and not intent.is_symlink():
                    status = _read_automatic_status(directory)
                    if status is not None and status.get("state") in {
                        "completed",
                        "failed",
                        "cancelled",
                    }:
                        remove_pending_automatic_report(root, recording_id)
                        continue
                    with runtime._archive_jobs_lock:
                        existing = runtime._archive_jobs.get(intent_id)
                        existing_state = existing.get("state") if existing else None
                    if existing is not None:
                        if existing_state in {"completed", "failed", "cancelled"}:
                            remove_pending_automatic_report(root, recording_id)
                        continue
                    result = _recover_automatic_report(
                        runtime, recording_id, intent_id, directory
                    )
                    if result.get("state") in {"completed", "failed", "cancelled"}:
                        remove_pending_automatic_report(root, recording_id)
                    recovered += 1
                    continue

                if not _archive_job_capacity_available(runtime):
                    runtime._automatic_report_recovery_cursor = previous_cursor
                    return recovered
                from .automatic_reports import (
                    _speaker_publication_is_current,
                    maybe_schedule_automatic_report,
                )

                publication_completed = _speaker_publication_is_current(
                    runtime, recording_id, pending
                )
                result_intent = maybe_schedule_automatic_report(
                    runtime,
                    recording_id,
                    speaker_publication_completed=publication_completed,
                )
                if result_intent is None:
                    continue
                recovered += 1
                try:
                    result = runtime.archive_job_status(result_intent)
                except KeyError:
                    result = None
                if result and result.get("state") in {
                    "completed",
                    "failed",
                    "cancelled",
                }:
                    remove_pending_automatic_report(root, recording_id)
            except Exception:
                log.exception(
                    "Could not recover indexed automatic report from %s", name
                )
            if not runtime.accepting or not runtime._archive_lane_available():
                runtime._automatic_report_recovery_cursor = cursor
                return recovered
        cursor = next_cursor
        runtime._automatic_report_recovery_cursor = cursor
        if cursor is None:
            if wrapped:
                break
            wrapped = True
    return recovered


def recover_automatic_reports_on_startup(runtime):
    """Start non-blocking recovery discovery without delaying runtime setup."""
    existing = getattr(runtime, "_automatic_report_recovery_thread", None)
    if existing is not None and existing.is_alive():
        return existing
    import threading

    worker = threading.Thread(
        target=lambda: _scan_automatic_reports_on_startup(runtime),
        name="scarecrow-automatic-report-recovery",
        daemon=True,
    )
    runtime._automatic_report_recovery_thread = worker
    worker.start()
    return worker
