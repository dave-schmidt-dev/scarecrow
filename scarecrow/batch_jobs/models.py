"""Coordinator bindings and loss/snapshot dataclasses."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from scarecrow.config import Config
    from scarecrow.transcriber import Transcriber

    from .turn_clock import BatchTurn


@dataclass(slots=True)
class BatchCoordinatorBindings:
    """Callbacks + injected dependencies for BatchCoordinator.

    TranscriberBindings-style: a plain data holder, no behavior. Field
    signatures match the exact ScarecrowApp callables they're bound to today
    — see the comment on each field.

    Binding lifetime (footgun): every field EXCEPT the mute-state providers
    is captured by value once, at ScarecrowApp.__init__ time. If any bound
    callable (transcriber, on_transcript, on_warning, on_error, post_to_ui,
    on_status) is reassigned on the app AFTER construction, the coordinator
    keeps calling the stale original — the pre-extraction app.py did a fresh
    ``self._X(...)`` lookup per call. Today only mic/sys mute state is
    reassigned post-construction, which is why those two alone are passed as
    providers (``lambda: self._mic_muted``) that read live. Any future field
    that can be swapped at runtime must likewise become a provider.
    """

    transcriber: Transcriber | None
    # ScarecrowApp._record_transcript(text, batch_elapsed=None, *,
    # include_ui=True, source="mic") — records one finished transcript line.
    on_transcript: Callable[..., None]
    # ScarecrowApp._warn_transcript(message, *, dedup_key=None) — non-fatal
    # warning surfacing; dedup_key folds same-category warnings into one line.
    on_warning: Callable[..., None]
    # ScarecrowApp._show_error(message) — DISTINCT from on_warning. Used only
    # by flush_final's exception path (gated by include_ui at the call site).
    on_error: Callable[[str], None]
    # ScarecrowApp._post_to_ui(callback, *args) — marshal a worker-thread
    # callback onto the Textual event loop via call_from_thread.
    post_to_ui: Callable[..., None]
    cfg: Config
    # Per-source mute-state providers (ScarecrowApp._mic_muted / _sys_muted
    # read live, not snapshotted at construction).
    mic_muted: Callable[[], bool]
    sys_muted: Callable[[], bool]
    # CV-2 tripwire: True while a teardown worker (rotation / device switch /
    # device-refresh) owns the recorders off-loop. A runtime
    # backstop only for the three drain entry points below — the PRIMARY
    # gate stays at the app.py call sites (each already checks
    # ``_rotation_pending`` before ever calling into the coordinator).
    rotation_guard: Callable[[], bool]
    # ScarecrowApp._set_status(message, *, error=False) — used by the
    # circuit breaker and by boundary_drain's check_busy "queued" status.
    # Optional: callers that don't need it may pass None.
    on_status: Callable[..., None] | None = None
    # Fired with the batch source when a tick is skipped because that source's
    # previous transcription is still running (contract §3.5). Mirrors
    # TranscriberBindings.on_busy, which covers daemon-side backpressure; this
    # one covers coordinator-side backpressure. Optional.
    on_busy: Callable[[str], None] | None = None
    # Optional observation hook for deterministic replay/tests. It fires only
    # after admission, before the worker is queued, and never replaces job
    # execution.
    on_submit: Callable[[str, object, int], None] | None = None
    # Receives each completed turn with its job's frozen source span map. Fires
    # on the worker thread after the transcript is delivered; None keeps the
    # TUI path unchanged.
    on_turn: Callable[[BatchTurn], None] | None = None


@dataclass
class BatchLossLedger:
    """Per-session accounting of every batch this coordinator did not deliver.

    Task 1.5 contract §3.5. Before this existed the in-flight skip in
    ``submit`` was a bare ``log.warning``: audio was dropped with no counter
    and no surface, which is a silent loss (INV-1). Every discard path now
    lands in exactly one bucket, and ``dropped_audio_seconds`` is the number
    a human actually cares about.
    """

    busy_skips: int = 0
    inflight_skips: int = 0
    breaker_skips: int = 0
    stale_drops: int = 0
    timeout_drops: int = 0
    transport_drops: int = 0
    unavailable_drops: int = 0
    gpu_drops: int = 0
    worker_drops: int = 0
    protocol_drops: int = 0
    failed_drops: int = 0
    dropped_audio_seconds: float = 0.0

    def record(self, bucket: str, samples: int = 0, *, sample_rate: int) -> None:
        """Increment *bucket* and, when audio was lost with it, the seconds."""
        setattr(self, bucket, getattr(self, bucket, 0) + 1)
        if samples and sample_rate > 0:
            self.dropped_audio_seconds += samples / sample_rate

    @property
    def total_drops(self) -> int:
        return sum(
            value
            for name, value in vars(self).items()
            if name != "dropped_audio_seconds" and isinstance(value, int)
        )

    def as_dict(self) -> dict[str, float]:
        return dict(vars(self))


@dataclass(frozen=True, slots=True)
class BatchLossSnapshot:
    """Immutable loss counters exposed through ``BatchSnapshot``."""

    busy_skips: int
    inflight_skips: int
    breaker_skips: int
    stale_drops: int
    timeout_drops: int
    transport_drops: int
    unavailable_drops: int
    gpu_drops: int
    worker_drops: int
    protocol_drops: int
    failed_drops: int
    dropped_audio_seconds: float


@dataclass(frozen=True, slots=True)
class BatchSnapshot:
    """Immutable coordinator state projection for callers and teardown."""

    generation: int
    pending_futures: tuple[Future, ...]
    pending_count: int
    active_count: int
    mic_busy: bool
    sys_busy: bool
    mic_window_start: int
    sys_window_start: int
    low_floor_streak: int
    low_floor_pending_count: int
    low_floor_pending_elapsed: int | None
    loss: BatchLossSnapshot
    # Where dropped audio sat (DroppedIntervalLog.snapshot): kept out of
    # ``loss`` so status telemetry stays a flat set of numbers.
    dropped: tuple[tuple[dict, ...], int] = ((), 0)


@dataclass(frozen=True)
class BatchTerminalResources:
    """Exact admission-time ownership graph retained on uncertain closure."""

    ledger: object
    span_ledger: object
    executor: object
    futures: tuple[Future, ...]
    meta: tuple
    current: tuple
    queues: tuple
    spans: tuple
    producers: tuple = ()


@dataclass(frozen=True)
class BatchTerminalOutcome:
    """Batch closure proof; published text is never implicitly rolled back."""

    jobs_completed: bool = False
    final_tails_drained: bool = False
    executor_terminated: bool = False
    deliveries_terminated: bool = False
    deadline_exceeded: bool = False
    errors: tuple[BaseException, ...] = ()
    already_published: tuple[BatchTurn, ...] = ()
    resources: BatchTerminalResources | None = None
    final_jobs: tuple = ()
    shutdown_thread: object | None = None

    @property
    def ok(self) -> bool:
        """True only after every admitted effect and executor is proven closed."""
        return (
            self.jobs_completed
            and self.final_tails_drained
            and self.executor_terminated
            and self.deliveries_terminated
            and not self.deadline_exceeded
            and not self.errors
        )


class BatchTerminalError(RuntimeError):
    """A terminal failure retaining original errors and owned resources."""

    def __init__(self, outcome: BatchTerminalOutcome) -> None:
        self.outcome = outcome
        counts: dict[tuple[type, str], int] = {}
        for error in outcome.errors:
            key = (type(error), str(error))
            counts[key] = counts.get(key, 0) + 1
        parts = []
        for (_err_type, msg), count in counts.items():
            if count > 1:
                parts.append(f"{msg} (x{count})")
            else:
                parts.append(msg)
        detail = "; ".join(parts)
        super().__init__(f"Batch terminal failure: {detail or 'deadline exceeded'}")
