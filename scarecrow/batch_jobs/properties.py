"""
Compatibility property views over
BatchWindowPolicy/BatchCircuitBreakerPolicy/BatchJobLedger state, preserving the
coordinator's original attribute names.
"""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor


class _CoordinatorPropertiesMixin:
    """
    Compatibility property views over
    BatchWindowPolicy/BatchCircuitBreakerPolicy/BatchJobLedger state, preserving the
    coordinator's original attribute names.
    """

    @property
    def _batch_window_start(self) -> int:
        """Compatibility view over :class:`BatchWindowPolicy`."""
        return self._window_policy.mic_start

    @_batch_window_start.setter
    def _batch_window_start(self, value: int) -> None:
        self._window_policy.mic_start = value

    @property
    def _sys_batch_window_start(self) -> int:
        """Compatibility view over :class:`BatchWindowPolicy`."""
        return self._window_policy.sys_start

    @_sys_batch_window_start.setter
    def _sys_batch_window_start(self, value: int) -> None:
        self._window_policy.sys_start = value

    @property
    def _circuit_breaker_shown(self) -> bool:
        return self._breaker_policy.shown

    @_circuit_breaker_shown.setter
    def _circuit_breaker_shown(self, value: bool) -> None:
        self._breaker_policy.shown = value

    @property
    def _breaker_opened_at(self) -> float | None:
        return self._breaker_policy.opened_at

    @_breaker_opened_at.setter
    def _breaker_opened_at(self, value: float | None) -> None:
        self._breaker_policy.opened_at = value

    @property
    def _breaker_cooldown(self) -> float:
        return self._breaker_policy.cooldown

    @_breaker_cooldown.setter
    def _breaker_cooldown(self, value: float) -> None:
        self._breaker_policy.cooldown = value

    @property
    def _breaker_probe_inflight(self) -> bool:
        return self._breaker_policy.probe_inflight

    @_breaker_probe_inflight.setter
    def _breaker_probe_inflight(self, value: bool) -> None:
        self._breaker_policy.probe_inflight = value

    @property
    def _executor(self) -> ThreadPoolExecutor | None:
        return self._jobs.executor

    @_executor.setter
    def _executor(self, value: ThreadPoolExecutor | None) -> None:
        self._jobs.executor = value

    @property
    def _batch_futures(self) -> set[Future[str | None]]:
        return self._jobs.futures

    @_batch_futures.setter
    def _batch_futures(self, value: set[Future[str | None]]) -> None:
        self._jobs.futures = value

    @property
    def _batch_meta(self) -> dict[Future[str | None], tuple[str, int]]:
        return self._jobs.meta

    @_batch_meta.setter
    def _batch_meta(self, value: dict[Future[str | None], tuple[str, int]]) -> None:
        self._jobs.meta = value

    @property
    def _mic_future(self) -> Future[str | None] | None:
        return self._jobs.current["mic"]

    @_mic_future.setter
    def _mic_future(self, value: Future[str | None] | None) -> None:
        self._jobs.current["mic"] = value

    @property
    def _sys_future(self) -> Future[str | None] | None:
        return self._jobs.current["sys"]

    @_sys_future.setter
    def _sys_future(self, value: Future[str | None] | None) -> None:
        self._jobs.current["sys"] = value

    @property
    def _mic_queue(self) -> list[Future[str | None]]:
        return self._jobs.queues["mic"]

    @_mic_queue.setter
    def _mic_queue(self, value: list[Future[str | None]]) -> None:
        self._jobs.queues["mic"] = value

    @property
    def _sys_queue(self) -> list[Future[str | None]]:
        return self._jobs.queues["sys"]

    @_sys_queue.setter
    def _sys_queue(self, value: list[Future[str | None]]) -> None:
        self._jobs.queues["sys"] = value
