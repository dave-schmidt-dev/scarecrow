"""Public batch-coordination facade.

The facade owns the deliberately small caller contract. Job execution and
future ordering live in :mod:`scarecrow.batch_jobs`; VAD and gate policy live
in :mod:`scarecrow.batch_policy`. Keeping the composition boundary explicit
prevents private implementation helpers from becoming application API.
"""

from __future__ import annotations

from typing import Any

from scarecrow.batch_jobs import (
    BatchCoordinatorBindings,
    BatchJobLedger,
    BatchLossLedger,
    BatchSnapshot,
    _BatchCoordinatorCore,
)
from scarecrow.batch_jobs.models import BatchTerminalError, BatchTerminalOutcome
from scarecrow.batch_jobs.turn_clock import BatchTurn
from scarecrow.batch_policy import (
    BatchCircuitBreakerPolicy,
    BatchGatePolicy,
    BatchWindowPolicy,
)


class BatchCoordinator:
    """Compose policy-aware jobs and truthful terminal closure."""

    _MAX_CONSECUTIVE_FAILURES = _BatchCoordinatorCore._MAX_CONSECUTIVE_FAILURES
    _BREAKER_COOLDOWN_START = _BatchCoordinatorCore._BREAKER_COOLDOWN_START
    _BREAKER_COOLDOWN_MAX = _BatchCoordinatorCore._BREAKER_COOLDOWN_MAX
    _WORKER_DRAIN_TIMEOUT = _BatchCoordinatorCore._WORKER_DRAIN_TIMEOUT

    def __init__(self, bindings: BatchCoordinatorBindings) -> None:
        self._impl = _BatchCoordinatorCore(bindings)

    def poll_drain(self, mic: Any, sys_cap: Any, elapsed: int) -> None:
        self._impl._poll_drain(mic, sys_cap, elapsed)

    def boundary_drain(
        self, mic: Any, sys_cap: Any, elapsed: int, *, check_busy: bool = False
    ) -> None:
        self._impl._boundary_drain(mic, sys_cap, elapsed, check_busy=check_busy)

    def pause_drain(self, mic: Any, sys_cap: Any, elapsed: int) -> None:
        self._impl._pause_drain(mic, sys_cap, elapsed)

    def submit(
        self,
        source: str,
        audio: Any,
        elapsed: int,
        span_map: Any = None,
        *,
        window_boundary: bool = False,
    ) -> bool:
        """Submit *audio*; ``window_boundary`` stamps a mic tail from its window.

        With ``window_boundary`` the audio is the tail of the current mic
        window (a raw-to-AEC handoff): it is stamped at the window start and
        the window advances to *elapsed*. Otherwise *elapsed* is the stamp.
        """
        if window_boundary and source == "mic":
            return self._impl._submit_mic_handoff(audio, elapsed, span_map)
        return self._impl._submit(source, audio, elapsed, span_map)

    def reap(self) -> None:
        self._impl._reap()

    def flush_final(self, mic: Any, sys_cap: Any, *, include_ui: bool = True) -> None:
        self._impl._flush_final(mic, sys_cap, include_ui=include_ui)

    @property
    def snapshot(self) -> BatchSnapshot:
        return self._impl._snapshot()

    def record_loss(self, bucket: str, samples: int = 0) -> None:
        self._impl._record_loss(bucket, samples)

    def reset_windows(self, elapsed: int) -> None:
        self._impl._reset_windows(elapsed)

    def set_ignore_results(self, value: bool) -> None:
        self._impl._set_ignore_results(value)

    def shutdown(self, *, wait: bool = True, grace_seconds: float = 10.0) -> None:
        self._impl._shutdown(wait=wait, grace_seconds=grace_seconds)

    def on_result(self, text: str, elapsed: int, *, source: str = "mic") -> None:
        self._impl._on_result(text, elapsed, source=source)

    def mute_boundary(self, source: str, recorder: Any, elapsed: int) -> None:
        self._impl._mute_boundary(source, recorder, elapsed)

    def device_rebuild_boundary(
        self, source: str, elapsed: int, recorder: Any = None
    ) -> None:
        self._impl._device_rebuild_boundary(source, elapsed, recorder)

    def shutdown_flush(
        self, mic: Any, sys_cap: Any, *, include_ui: bool = False
    ) -> bool:
        return self._impl._shutdown_flush(mic, sys_cap, include_ui=include_ui)

    def terminate(
        self,
        mic: Any,
        sys_cap: Any,
        *,
        deadline: float,
        flush: bool = True,
        include_ui: bool = False,
    ) -> BatchTerminalOutcome:
        """Prove one terminal batch effect within the admitted absolute deadline."""
        return self._impl._terminate(
            mic, sys_cap, deadline=deadline, flush=flush, include_ui=include_ui
        )


__all__ = [
    "BatchCircuitBreakerPolicy",
    "BatchCoordinator",
    "BatchCoordinatorBindings",
    "BatchGatePolicy",
    "BatchJobLedger",
    "BatchLossLedger",
    "BatchSnapshot",
    "BatchTerminalError",
    "BatchTerminalOutcome",
    "BatchTurn",
    "BatchWindowPolicy",
]
