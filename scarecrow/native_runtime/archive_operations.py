"""Bounded archive dispatch using the coordinator's existing executor and locks."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from concurrent.futures import Future
from pathlib import Path

from scarecrow.archive_model_worker import drain_child
from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_executor.legacy_reprocessing import validate_recovery_selection
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.recording_document import (
    DocumentValidationError,
    RecordingDocumentError,
    validate_fields,
)
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse

from .archive_component_jobs import ARCHIVE_JOB_COMMANDS
from .archive_requests import record_failure
from .primitives import log
from .report_jobs import REPORT_COMMANDS, dispatch_report_command

#: ``live_speaker_op`` ops that only read and so skip the lifecycle lane.
READ_ONLY_SPEAKER_OPS = ("snapshot", "recall_organization")


def is_read_only_snapshot(parsed) -> bool:
    """Return True for snapshot reads that never mutate or need the capture lease.

    ``live_summary_snapshot`` and ``agenda_snapshot`` re-emit persisted
    sidecars. ``live_speaker_op`` qualifies only for ``op == "snapshot"`` and
    the read-only ``recall_organization`` scan (which must not hold the
    lifecycle lane while it reads earlier recordings): every other op appends
    to the speaker journal and stays on the exclusive lifecycle lane.
    """
    if parsed.name in {
        CommandName.LIVE_SUMMARY_SNAPSHOT,
        CommandName.AGENDA_SNAPSHOT,
    }:
        return True
    return (
        parsed.name is CommandName.LIVE_SPEAKER_OP
        and parsed.payload.get("op") in READ_ONLY_SPEAKER_OPS
    )


def _execute(runtime, parsed) -> RuntimeResponse:
    """Run one off-lease command: an archive command or a read-only snapshot."""
    if not is_read_only_snapshot(parsed):
        return runtime.dispatch_archive_command(parsed)
    try:
        result = {"payload": runtime._dispatch_validated(parsed)}
    except RuntimeCommandError as exc:
        result = {"error_code": exc.code, "error": str(exc)}
    return RuntimeResponse(
        parsed.request_id,
        "payload" in result,
        runtime.state,
        command=parsed.name.value,
        **result,
    )


def dispatch_archive_operation(
    runtime, parsed, requested_id, *, deadline=None, on_complete=None, inline=False
) -> OperationHandle:
    """Retain root admission through queued work and its completion callback."""
    from scarecrow.session.rename_handoff import RecordingFence

    permit = None
    resolver = getattr(runtime, "archive_command_address", None)
    address = (
        resolver(parsed)
        if resolver
        else parsed.payload.get(
            "address",
            parsed.payload.get("session_id", parsed.payload.get("recording_id")),
        )
    )
    store = getattr(runtime, "document_store", None)
    if (
        store is not None
        and address
        and not parsed.name.value.startswith("recording_trash_")
    ):
        try:
            permit = RecordingFence(store.recordings_root).acquire(address)
        except Exception as exc:
            # Preserve the ordinary archive error boundary and callback outcome.
            return _rejected_archive(runtime, parsed, requested_id, exc, on_complete)

    def completed(outcome):
        try:
            if on_complete is not None:
                on_complete(outcome)
        finally:
            if permit is not None:
                permit.release()

    try:
        return _dispatch_archive_operation(
            runtime,
            parsed,
            requested_id,
            deadline=deadline,
            on_complete=completed,
            inline=inline,
        )
    except BaseException:
        if permit is not None:
            permit.release()
        raise


def _rejected_archive(runtime, parsed, requested_id, exc, on_complete):
    """Produce a terminal fenced result without submitting a callback owner."""
    now = time.monotonic()
    response = RuntimeResponse(
        parsed.request_id,
        False,
        runtime.state,
        error_code=(
            RuntimeErrorCode.DOCUMENT_VALIDATION
            if isinstance(exc, DocumentValidationError)
            else RuntimeErrorCode.INVALID_STATE
        ),
        error=str(exc),
        command=parsed.name.value,
    )
    token = OperationToken(requested_id, 0, OperationKind.COMMAND, now, now)
    outcome = OperationOutcome(
        operation_id=requested_id,
        generation=0,
        kind=OperationKind.COMMAND,
        state=OperationState.FAILED,
        ok=False,
        result=response,
        admitted_at=now,
        completed_at=now,
    )
    future = Future()
    future.set_result(outcome)
    if on_complete is not None:
        try:
            on_complete(outcome)
        except Exception:
            log.exception("archive rejected on_complete failed")
    return OperationHandle(token, future)


def _dispatch_archive_operation(
    runtime, parsed, requested_id, *, deadline=None, on_complete=None, inline=False
) -> OperationHandle:
    """Admit archive or read-only snapshot work without the capture lifecycle lane."""
    now = time.monotonic()
    rel_deadline = deadline if deadline is not None else 30.0
    abs_deadline = now + rel_deadline
    token = OperationToken(
        operation_id=requested_id,
        generation=0,
        kind=OperationKind.COMMAND,
        admitted_at=now,
        deadline=abs_deadline,
    )
    future: Future[OperationOutcome] = Future()

    if getattr(runtime, "_archive_shutting_down", False) or not getattr(
        runtime, "_accepting", True
    ):
        outcome = OperationOutcome(
            operation_id=requested_id,
            generation=0,
            kind=OperationKind.COMMAND,
            state=OperationState.FAILED,
            ok=False,
            error="archive service is shutting down",
            error_code=RuntimeErrorCode.SHUTTING_DOWN.value,
            result=RuntimeResponse(
                parsed.request_id,
                False,
                runtime.state,
                error_code=RuntimeErrorCode.SHUTTING_DOWN,
                error="archive service is shutting down",
                command=parsed.name.value,
            ),
            admitted_at=now,
            completed_at=time.monotonic(),
        )
        future.set_result(outcome)
        if on_complete is not None:
            try:
                on_complete(outcome)
            except Exception:
                log.exception("runtime on_complete failed")
        return OperationHandle(token, future)

    with runtime._archive_pending_lock:
        if runtime._archive_pending >= runtime._archive_max_pending:
            outcome = OperationOutcome(
                operation_id=requested_id,
                generation=0,
                kind=OperationKind.COMMAND,
                state=OperationState.FAILED,
                ok=False,
                error="archive task queue full",
                error_code=RuntimeErrorCode.BUSY.value,
                result=RuntimeResponse(
                    parsed.request_id,
                    False,
                    runtime.state,
                    error_code=RuntimeErrorCode.BUSY,
                    error="archive task queue full",
                    command=parsed.name.value,
                ),
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    log.exception("runtime on_complete failed")
            return OperationHandle(token, future)
        runtime._archive_pending += 1

    def run_archive() -> None:
        try:
            if time.monotonic() >= abs_deadline:
                response = RuntimeResponse(
                    request_id=parsed.request_id,
                    command=parsed.name.value,
                    ok=False,
                    state=runtime.state,
                    error_code=RuntimeErrorCode.TIMEOUT,
                    error="archive deadline expired before execution",
                )
            else:
                response = _execute(runtime, parsed)
            outcome = OperationOutcome(
                operation_id=requested_id,
                generation=0,
                kind=OperationKind.COMMAND,
                state=(
                    OperationState.COMPLETED if response.ok else OperationState.FAILED
                ),
                ok=response.ok,
                result=response,
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    log.exception("archive on_complete failed")
        except Exception as exc:
            log.exception("archive execution failed")
            outcome = OperationOutcome(
                operation_id=requested_id,
                generation=0,
                kind=OperationKind.COMMAND,
                state=OperationState.FAILED,
                ok=False,
                error=str(exc),
                error_code=RuntimeErrorCode.CAPTURE_FAILURE.value,
                result=RuntimeResponse(
                    parsed.request_id,
                    False,
                    runtime.state,
                    error_code=RuntimeErrorCode.CAPTURE_FAILURE,
                    error=str(exc),
                    command=parsed.name.value,
                ),
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    log.exception("archive on_complete failed")
        finally:
            with runtime._archive_pending_lock:
                runtime._archive_pending = max(0, runtime._archive_pending - 1)

    if inline:
        run_archive()
    else:
        try:
            runtime._archive_executor.submit(run_archive)
        except RuntimeError as exc:
            with runtime._archive_pending_lock:
                runtime._archive_pending = max(0, runtime._archive_pending - 1)
            admission_code = (
                RuntimeErrorCode.BUSY
                if str(exc) == "archive executor queue full"
                else RuntimeErrorCode.SHUTTING_DOWN
            )
            outcome = OperationOutcome(
                operation_id=requested_id,
                generation=0,
                kind=OperationKind.COMMAND,
                state=OperationState.FAILED,
                ok=False,
                error=str(exc),
                error_code=admission_code.value,
                result=RuntimeResponse(
                    parsed.request_id,
                    False,
                    runtime.state,
                    error_code=admission_code,
                    error=str(exc),
                    command=parsed.name.value,
                ),
                admitted_at=now,
                completed_at=time.monotonic(),
            )
            future.set_result(outcome)
            if on_complete is not None:
                try:
                    on_complete(outcome)
                except Exception:
                    log.exception("runtime on_complete failed")
    return OperationHandle(token, future)


class ArchiveOperationsMixin:
    def dispatch_archive_command(self, command):
        address = self.archive_command_address(command)
        try:
            with (
                self.document_store.trash_fence.acquire(address)
                if address
                else contextlib.nullcontext()
            ) as permit:
                if permit is not None:
                    permit.check_current()
                if command.name.value in ARCHIVE_JOB_COMMANDS:
                    result = self.dispatch_archive_job(command)
                else:
                    result = super().dispatch_archive_command(command)
                if permit is not None:
                    permit.check_current()
                return result
        except (RecordingDocumentError, OSError) as exc:
            return RuntimeResponse(
                command.request_id,
                False,
                self.state,
                error_code=(
                    RuntimeErrorCode.DOCUMENT_VALIDATION
                    if isinstance(exc, DocumentValidationError)
                    else RuntimeErrorCode.INVALID_STATE
                ),
                error="recording archive admission fenced",
                command=command.name.value,
            )

    def archive_command_address(self, command):
        """Resolve one command against its frozen target before root admission."""
        if command.name.value.startswith("recording_trash_"):
            return None
        if (
            command.name is CommandName.RECORDING_ATTACHMENTS
            and command.payload.get("action") == "list"
        ):
            # Listing attachments is strictly read-only and creates no ledger.
            return None
        if command.name in {
            CommandName.LIVE_SUMMARY_SNAPSHOT,
            CommandName.AGENDA_SNAPSHOT,
        }:
            active = self._capture_session_id()
            store = getattr(self, "document_store", None)
            if active and store is not None:
                # The store's root is resolved; resolve the session the same way
                # so a symlinked recordings root still matches.
                session = Path(active).resolve()
                if session.parent == store.recordings_root:
                    return session.name
        if command.name is CommandName.RECORDING_AGENDA:
            if set(command.payload) != {"address"}:
                return None
            value = command.payload.get("address")
            return value if isinstance(value, str) and value.strip() else None
        for key in ("recording_id", "session_id", "address"):
            value = command.payload.get(key)
            if isinstance(value, str) and value:
                return value
        intent = command.payload.get("intent_id")
        if isinstance(intent, str):
            with self._archive_jobs_lock:
                job = self._archive_jobs.get(intent)
                if job is not None:
                    return json.loads(job["raw"])["recording_id"]
        return None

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
        except (ValueError, TypeError, KeyError, OSError) as exc:
            return RuntimeResponse(
                command.request_id,
                False,
                self.state,
                error_code=RuntimeErrorCode.INVALID_COMMAND,
                error=record_failure(exc, "archive_job_rejected", "command", "job"),
                command=command.name.value,
            )

    def drain_archive_jobs_for_trash(self, address):
        """Drain this record after durable freeze, outside every gate mutex."""
        deadline = time.monotonic() + 5.0
        with self._archive_jobs_lock:
            jobs = [
                (intent, job)
                for intent, job in self._archive_jobs.items()
                if json.loads(job["raw"])["recording_id"] == address
            ]
            for _, job in jobs:
                job["cancel"].set()
                if job["state"] in {"admitted", "deferred", "running"}:
                    job["state"] = "cancelled"
            permit = self._postprocessing_root_permit
            summary_worker = (
                self._postprocessing_root_worker
                if permit is not None and permit.address == address
                else None
            )
        for _intent, job in jobs:
            child, worker = job.get("child"), job.get("worker")
            if child is not None and not drain_child(child, deadline):
                raise RuntimeError("archive child termination unproven")
            if worker is not None:
                if worker is threading.current_thread():
                    raise RuntimeError("archive worker cannot drain itself")
                worker.join(max(0.0, deadline - time.monotonic()))
                if worker.is_alive():
                    raise RuntimeError("archive worker drain unproven")
            resident = getattr(self.capture, "_archive_resident_child", None)
            if resident is not None and (
                resident is not child
                or not self.capture.drain_archive_model_job(deadline)
            ):
                raise RuntimeError("archive resident drain unproven")
            with self._archive_jobs_lock:
                job["reaped"] = True
                if self._archive_model_child is child and child is not None:
                    self._archive_model_child = None
                    with self._components_lock:
                        if self._archive_model_lease_owned:
                            self._component_settings_busy = False
                            self._archive_model_lease_owned = False
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
        if summary_worker is not None:
            if summary_worker is threading.current_thread():
                raise RuntimeError("post-session worker cannot drain itself")
            summary_worker.join(max(0.0, deadline - time.monotonic()))
            if summary_worker.is_alive():
                raise RuntimeError("post-session worker drain unproven")
            self._release_postprocessing_permit(summary_worker)

    def _release_archive_worker_permit(self, intent_id, worker):
        worker.join()
        with self._archive_jobs_lock:
            job = self._archive_jobs[intent_id]
            if (
                job.get("worker") is worker
                and job.get("reaped")
                and job["state"] in {"completed", "failed", "cancelled"}
            ):
                held = job.pop("permit", None)
                if held is not None:
                    held.release()
        resume = getattr(self, "resume_deferred_archive_jobs", None)
        if callable(resume):
            resume()


@contextlib.contextmanager
def recovery_admission(runtime, parsed):
    """Keep selected recovery I/O under root authority before owner admission."""
    permit = None
    try:
        if parsed.name.value in {"start", "recover"}:
            runtime.drain_archive_jobs_for_start()
        if parsed.name is CommandName.RECOVER:
            try:
                target, _ = validate_recovery_selection(parsed.payload)
                permit = runtime.document_store.trash_fence.acquire(target)
            except (RecordingDocumentError, ValueError) as exc:
                raise RuntimeCommandError(
                    RuntimeErrorCode.INVALID_COMMAND
                    if isinstance(exc, ValueError)
                    else RuntimeErrorCode.INVALID_STATE,
                    str(exc),
                ) from exc
        yield
    finally:
        if permit is not None:
            permit.release()
