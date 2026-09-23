"""Bounded lifecycle admission shared by the TUI and native adapters.

This module owns operation identity, generation, exclusive admission, and
terminal outcomes.  It never constructs or mutates audio resources; callers
provide one operation callback that receives an immutable :class:`OperationToken`.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable, Mapping
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol


class OperationKind(StrEnum):
    """Named capture operations that require exclusive admission."""

    START = "start"
    PAUSE = "pause"
    RESUME = "resume"
    STOP = "stop"
    DISCARD = "discard"
    DISCARD_QUIT = "discard-quit"
    CLEANUP_AFTER_EXIT = "cleanup-after-exit"
    ROTATION = "rotation"
    RAW_DEVICE_RESTART = "raw-device-restart"
    AEC_REPLACEMENT = "aec-replacement"
    DEVICE_SWITCH = "device-switch"
    TOPOLOGY_REFRESH = "topology-refresh"
    SHUTDOWN = "shutdown"
    COMMAND = "command"


class OperationState(StrEnum):
    """State of one admitted operation lease."""

    PREPARING = "preparing"
    COMMITTING = "committing"
    ROLLING_BACK = "rolling-back"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"
    QUARANTINED = "quarantined"
    CANCELLED = "cancelled"


class LifecycleError(RuntimeError):
    """Base class for typed admission failures."""


class AdmissionBusyError(LifecycleError):
    """Another exclusive operation currently owns the capture lease."""


class OperationConflictError(LifecycleError):
    """An operation ID was reused for different work."""


class LifecycleClosedError(LifecycleError):
    """No new operation may be admitted after shutdown intent."""


@dataclass(frozen=True, slots=True)
class OperationToken:
    """Immutable identity passed to a resource operation."""

    operation_id: str
    generation: int
    kind: OperationKind
    admitted_at: float
    deadline: float

    @property
    def remaining(self) -> float:
        """Return the current bounded wait budget."""
        return max(0.0, self.deadline - time.monotonic())


@dataclass(slots=True)
class OperationLease:
    """Owner-held mutable record for one immutable operation token."""

    token: OperationToken
    state: OperationState = OperationState.PREPARING
    resources: object | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)
    expired: bool = False
    on_complete: list[Callable[[OperationOutcome], object]] = field(
        default_factory=list
    )


@dataclass(frozen=True, slots=True)
class OperationOutcome:
    """Exactly-once terminal result of an admitted operation."""

    operation_id: str
    generation: int
    kind: OperationKind
    state: OperationState
    ok: bool
    result: object | None = None
    error: str | None = None
    quarantined: bool = False
    stale: bool = False
    admitted_at: float = 0.0
    completed_at: float = 0.0
    error_code: str | None = None

    @property
    def payload(self) -> object | None:
        """Compatibility name for adapters that call results payloads."""
        return self.result

    @property
    def response(self) -> object | None:
        """Compatibility name for a coordinator response result."""
        return self.result


@dataclass(frozen=True, slots=True)
class OperationProgress:
    """Visible bounded progress emitted while an operation is pending."""

    operation_id: str
    generation: int
    kind: OperationKind
    stage: str
    remaining: float


class OperationScheduler(Protocol):
    """Minimal scheduler seam used by tests and lifecycle adapters."""

    def submit(self, fn: Callable[[], object]) -> Future[object]: ...

    def call_later(self, delay: float, fn: Callable[[], object]) -> object: ...


class OperationHandle:
    """Non-blocking handle returned immediately after admission."""

    def __init__(self, token: OperationToken, future: Future[OperationOutcome]) -> None:
        self.token = token
        self.future = future

    @property
    def operation_id(self) -> str:
        return self.token.operation_id

    @property
    def generation(self) -> int:
        return self.token.generation

    @property
    def done(self) -> bool:
        return self.future.done()

    def wait(self, timeout: float | None = None) -> OperationOutcome:
        """Wait for the terminal outcome with the caller's own bound."""
        return self.future.result(timeout=timeout)

    def result(self, timeout: float | None = None) -> OperationOutcome:
        """Alias for :meth:`wait` used by Future-style callers."""
        return self.wait(timeout)


class CaptureLifecycle:
    """Single operation-ID, generation, and exclusive-lease authority."""

    def __init__(
        self,
        *,
        executor: Executor | None = None,
        scheduler: OperationScheduler | None = None,
        clock: Callable[[], float] = time.monotonic,
        default_deadline: float = 30.0,
        on_progress: Callable[[OperationProgress], object] | None = None,
        on_outcome: Callable[[OperationOutcome], object] | None = None,
    ) -> None:
        self._clock = clock
        self._default_deadline = max(0.001, float(default_deadline))
        self._executor = executor or ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="capture-lifecycle"
        )
        self._owns_executor = executor is None
        self._scheduler = scheduler
        self._on_progress = on_progress
        self._on_outcome = on_outcome
        self._lock = threading.RLock()
        self._generation = 0
        self._active: OperationLease | None = None
        self._handles: dict[str, OperationHandle] = {}
        self._outcomes: dict[str, OperationOutcome] = {}
        self._signatures: dict[str, tuple[OperationKind, str]] = {}
        self._accepting = True

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def active(self) -> OperationLease | None:
        with self._lock:
            return self._active

    @property
    def accepting(self) -> bool:
        with self._lock:
            return self._accepting

    @property
    def runs_inline(self) -> bool:
        """Whether the configured executor runs work on its submitter thread.

        Production uses the lifecycle's thread-pool executor.  This seam lets
        focused tests inject a deterministic executor without bypassing
        admission or terminal-outcome handling.
        """
        return bool(getattr(self._executor, "runs_inline", False))

    def replace_executor(
        self, executor: Executor, *, owns_executor: bool = False
    ) -> None:
        """Replace an idle lifecycle executor.

        Callers may only replace the executor before admitting work so an
        operation can never move between execution pools mid-lease.
        """
        with self._lock:
            if self._active is not None:
                raise LifecycleError(
                    "cannot replace executor while an operation is active"
                )
            previous = self._executor
            previous_owned = self._owns_executor
            self._executor = executor
            self._owns_executor = owns_executor
        if previous_owned:
            previous.shutdown(wait=False, cancel_futures=True)

    def dispatch_operation(
        self,
        kind: OperationKind | str,
        operation: Callable[[OperationToken], object],
        *,
        operation_id: str | None = None,
        deadline: float | None = None,
        resources: object | None = None,
        metadata: Mapping[str, object] | None = None,
        success: Callable[[object], bool] | None = None,
        rollback: Callable[[OperationToken, BaseException], object] | None = None,
        on_complete: Callable[[OperationOutcome], object] | None = None,
        inline: bool = False,
    ) -> OperationHandle:
        """Admit and schedule one operation without blocking the caller."""
        normalized = self._normalize_kind(kind)
        op_id = str(operation_id or uuid.uuid4().hex)
        fingerprint = repr(dict(metadata or {}))
        deferred_outcome: OperationOutcome | None = None
        deferred_callbacks: tuple[Callable[[OperationOutcome], object], ...] = ()
        # Rejections are new outcomes and reach the global observer; a dedupe
        # replays an outcome it already saw.
        deferred_global = True
        with self._lock:
            existing = self._handles.get(op_id)
            if existing is not None:
                if self._signatures[op_id] != (normalized, fingerprint):
                    raise OperationConflictError(
                        f"operation ID {op_id} was reused with different parameters"
                    )
                outcome = self._outcomes.get(op_id)
                if outcome is not None:
                    deferred_outcome = outcome
                    if on_complete is not None:
                        deferred_callbacks = (on_complete,)
                elif (
                    on_complete is not None
                    and self._active is not None
                    and self._active.token.operation_id == op_id
                ):
                    self._active.on_complete.append(on_complete)
                deferred_global = False
                handle = existing
                lease = None
            elif not self._accepting:
                handle, deferred_outcome, deferred_callbacks = self._failed_handle(
                    op_id,
                    normalized,
                    LifecycleClosedError("capture lifecycle is shutting down"),
                    fingerprint=fingerprint,
                    on_complete=on_complete,
                )
                lease = None
            elif self._active is not None:
                handle, deferred_outcome, deferred_callbacks = self._failed_handle(
                    op_id,
                    normalized,
                    AdmissionBusyError(
                        f"{self._active.token.kind.value} operation is active"
                    ),
                    fingerprint=fingerprint,
                    on_complete=on_complete,
                )
                lease = None
            else:
                now = self._clock()
                self._generation += 1
                token = OperationToken(
                    operation_id=op_id,
                    generation=self._generation,
                    kind=normalized,
                    admitted_at=now,
                    deadline=now
                    + (
                        self._default_deadline
                        if deadline is None
                        else max(0.001, deadline)
                    ),
                )
                lease = OperationLease(
                    token=token,
                    resources=resources,
                    metadata=dict(metadata or {}),
                    on_complete=[on_complete] if on_complete is not None else [],
                )
                future: Future[OperationOutcome] = Future()
                handle = OperationHandle(token, future)
                self._active = lease
                self._handles[op_id] = handle
                self._signatures[op_id] = (normalized, fingerprint)
        if deferred_outcome is not None:
            self._emit_outcome(
                deferred_outcome,
                callbacks=deferred_callbacks,
                emit_global=deferred_global,
            )
            return handle
        if lease is None:
            return handle
        self._progress(lease, "admitted")
        self._schedule_expiry(lease, handle)

        def run() -> None:
            try:
                with self._lock:
                    if self._active is not lease or lease.expired:
                        return
                    lease.state = OperationState.COMMITTING
                result = operation(token)
                is_success = success(result) if success is not None else True
                self._finish(
                    lease,
                    handle,
                    ok=bool(is_success),
                    result=result,
                    error=None if is_success else "operation rejected",
                )
            except BaseException as exc:
                if rollback is not None:
                    with self._lock:
                        lease.state = OperationState.ROLLING_BACK
                    with suppress(BaseException):
                        rollback(token, exc)
                self._finish(
                    lease,
                    handle,
                    ok=False,
                    error=str(exc),
                )

        if inline:
            run()
        else:
            self._submit(run)
        return handle

    submit = dispatch_operation

    def expire(self, operation_id: str, *, reason: str = "deadline exceeded") -> bool:
        """Expire one active operation and quarantine its unresolved outcome."""
        with self._lock:
            lease = self._active
            handle = self._handles.get(operation_id)
            if (
                lease is None
                or handle is None
                or lease.token.operation_id != operation_id
            ):
                return False
            lease.expired = True
            lease.state = OperationState.QUARANTINED
            self._generation += 1
            outcome = OperationOutcome(
                operation_id=operation_id,
                generation=lease.token.generation,
                kind=lease.token.kind,
                state=OperationState.QUARANTINED,
                ok=False,
                error=reason,
                error_code="timeout",
                quarantined=True,
                admitted_at=lease.token.admitted_at,
                completed_at=self._clock(),
            )
            self._active = None
            self._outcomes[operation_id] = outcome
            if not handle.future.done():
                handle.future.set_result(outcome)
            callbacks = tuple(lease.on_complete)
            lease.on_complete.clear()
        self._emit_outcome(outcome, callbacks=callbacks)
        return True

    def close(self) -> None:
        """Stop admission and expire the active operation, if any."""
        self.stop_admission(expire_active=True)
        if self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def stop_admission(self, *, expire_active: bool = True) -> None:
        """Stop new work, optionally expiring the current lease."""
        with self._lock:
            self._accepting = False
            active = self._active
        if expire_active and active is not None:
            self.expire(active.token.operation_id, reason="lifecycle closed")

    def outcome(self, operation_id: str) -> OperationOutcome | None:
        """Return a recorded terminal outcome, if one exists."""
        with self._lock:
            return self._outcomes.get(operation_id)

    def _submit(self, fn: Callable[[], object]) -> None:
        scheduler = self._scheduler
        submit = getattr(scheduler, "submit", None) if scheduler is not None else None
        if callable(submit):
            submit(fn)
        else:
            self._executor.submit(fn)

    def _schedule_expiry(self, lease: OperationLease, handle: OperationHandle) -> None:
        delay = max(0.001, lease.token.deadline - self._clock())

        def expire() -> None:
            self.expire(lease.token.operation_id)

        scheduler = self._scheduler
        call_later = (
            getattr(scheduler, "call_later", None) if scheduler is not None else None
        )
        if callable(call_later):
            call_later(delay, expire)
            return
        timer = threading.Timer(delay, expire)
        timer.daemon = True
        timer.start()

    def _finish(
        self,
        lease: OperationLease,
        handle: OperationHandle,
        *,
        ok: bool,
        result: object | None = None,
        error: str | None = None,
    ) -> None:
        with self._lock:
            if self._active is not lease or lease.expired:
                return
            lease.state = OperationState.COMPLETED if ok else OperationState.FAILED
            outcome = OperationOutcome(
                operation_id=lease.token.operation_id,
                generation=lease.token.generation,
                kind=lease.token.kind,
                state=lease.state,
                ok=ok,
                result=result,
                error=error,
                admitted_at=lease.token.admitted_at,
                completed_at=self._clock(),
            )
            self._active = None
            self._outcomes[lease.token.operation_id] = outcome
            if not handle.future.done():
                handle.future.set_result(outcome)
            callbacks = tuple(lease.on_complete)
            lease.on_complete.clear()
        self._emit_outcome(outcome, callbacks=callbacks)
        if outcome.kind is OperationKind.SHUTDOWN and self._owns_executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _failed_handle(
        self,
        operation_id: str,
        kind: OperationKind,
        error: BaseException,
        *,
        fingerprint: str = "",
        on_complete: Callable[[OperationOutcome], object] | None = None,
    ) -> tuple[
        OperationHandle,
        OperationOutcome,
        tuple[Callable[[OperationOutcome], object], ...],
    ]:
        now = self._clock()
        token = OperationToken(operation_id, self._generation, kind, now, now)
        future: Future[OperationOutcome] = Future()
        outcome = OperationOutcome(
            operation_id=operation_id,
            generation=self._generation,
            kind=kind,
            state=OperationState.FAILED,
            ok=False,
            error=str(error),
            error_code=(
                "busy"
                if isinstance(error, AdmissionBusyError)
                else "closed"
                if isinstance(error, LifecycleClosedError)
                else None
            ),
            admitted_at=now,
            completed_at=now,
        )
        future.set_result(outcome)
        handle = OperationHandle(token, future)
        self._handles[operation_id] = handle
        self._outcomes[operation_id] = outcome
        self._signatures[operation_id] = (kind, fingerprint)
        return handle, outcome, (on_complete,) if on_complete is not None else ()

    def _progress(self, lease: OperationLease, stage: str) -> None:
        if self._on_progress is None:
            return
        remaining = max(0.0, lease.token.deadline - self._clock())
        with suppress(Exception):
            self._on_progress(
                OperationProgress(
                    lease.token.operation_id,
                    lease.token.generation,
                    lease.token.kind,
                    stage,
                    remaining,
                )
            )

    def _emit_outcome(
        self,
        outcome: OperationOutcome,
        *,
        callbacks: tuple[Callable[[OperationOutcome], object], ...] = (),
        emit_global: bool = True,
    ) -> None:
        if emit_global and self._on_outcome is not None:
            with suppress(Exception):
                self._on_outcome(outcome)
        for callback in callbacks:
            with suppress(Exception):
                callback(outcome)

    @staticmethod
    def _normalize_kind(kind: OperationKind | str) -> OperationKind:
        if isinstance(kind, OperationKind):
            return kind
        try:
            return OperationKind(str(kind))
        except ValueError:
            return OperationKind(str(kind).lower().replace("_", "-"))


__all__ = [
    "AdmissionBusyError",
    "CaptureLifecycle",
    "LifecycleClosedError",
    "LifecycleError",
    "OperationConflictError",
    "OperationHandle",
    "OperationKind",
    "OperationLease",
    "OperationOutcome",
    "OperationProgress",
    "OperationScheduler",
    "OperationState",
    "OperationToken",
]


def _dispatch_rebuild_operation(
    app,
    kind: OperationKind,
    transaction: object,
    on_commit: Callable[[object], None],
    on_error: Callable[[Exception], None],
    *,
    operation_id: str,
    label: str,
) -> None:
    """Admit one device/AEC rebuild and marshal its commit to Textual.

    Production calls use the lifecycle's thread-pool worker, so hardware
    preparation is never performed on the Textual loop and the operation
    lease remains active through commit. Focused tests may inject an inline
    lifecycle executor while preserving the same admission path.
    """

    def execute(token: OperationToken) -> object:
        prepared = transaction.prepare()
        active = app._runtime_owner.lifecycle.active
        if (
            active is None
            or active.token.operation_id != token.operation_id
            or active.expired
        ):
            transaction.rollback()
            raise RuntimeError(f"{label} lifecycle lease is stale")
        committed = threading.Event()
        commit_error: list[BaseException] = []

        def commit_on_loop() -> None:
            try:
                on_commit(prepared)
            except BaseException as exc:
                commit_error.append(exc)
            finally:
                committed.set()

        if app._runtime_owner.lifecycle.runs_inline:
            commit_on_loop()
        else:
            app.call_from_thread(commit_on_loop)
        if not committed.wait(max(0.1, token.deadline - time.monotonic())):
            transaction.rollback()
            raise TimeoutError(f"{label} commit timed out")
        if commit_error:
            raise commit_error[0]
        return prepared

    def complete(outcome) -> None:
        if not outcome.ok:
            error = RuntimeError(outcome.error or f"{label} failed")
            if getattr(app, "_thread_id", None) == threading.get_ident():
                on_error(error)
            else:
                app._post_to_ui(on_error, error)

    app._runtime_owner.dispatch_capture_operation(
        kind,
        execute,
        operation_id=operation_id,
        deadline=30.0,
        on_complete=complete,
    )
