"""Bounded archive dispatch using the coordinator's existing executor and locks."""

from __future__ import annotations

import time
from concurrent.futures import Future

from scarecrow.capture_executor import RuntimeCommandError
from scarecrow.capture_lifecycle import (
    OperationHandle,
    OperationKind,
    OperationOutcome,
    OperationState,
    OperationToken,
)
from scarecrow.runtime_protocol import CommandName, RuntimeErrorCode, RuntimeResponse

from .primitives import log


def is_read_only_snapshot(parsed) -> bool:
    """Return True for snapshot reads that never mutate or need the capture lease.

    ``live_summary_snapshot`` re-emits a persisted sidecar. ``live_speaker_op``
    qualifies only for ``op == "snapshot"``: every other op appends to the
    speaker journal and stays on the exclusive lifecycle lane.
    """
    if parsed.name is CommandName.LIVE_SUMMARY_SNAPSHOT:
        return True
    return (
        parsed.name is CommandName.LIVE_SPEAKER_OP
        and parsed.payload.get("op") == "snapshot"
    )


def _execute(runtime, parsed) -> RuntimeResponse:
    """Run one off-lease command: an archive command or a read-only snapshot."""
    if not is_read_only_snapshot(parsed):
        return runtime.dispatch_archive_command(parsed)
    try:
        payload = runtime._dispatch_validated(parsed)
    except RuntimeCommandError as exc:
        return RuntimeResponse(
            parsed.request_id,
            False,
            runtime.state,
            error_code=exc.code,
            error=str(exc),
            command=parsed.name.value,
        )
    return RuntimeResponse(
        parsed.request_id,
        True,
        runtime.state,
        payload=payload,
        command=parsed.name.value,
    )


def dispatch_archive_operation(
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
