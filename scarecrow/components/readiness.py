"""Bounded asynchronous probes, isolated from capture and model execution."""

import asyncio
import math
import time
from collections.abc import Callable
from typing import Protocol

from .inventory import ComponentInventory
from .types import ComponentRole, ComponentRow, Observation, ReadinessState


class ReadinessProbe(Protocol):
    """Injected observation source; implementations must never load or download."""

    async def observe(self, role: ComponentRole) -> Observation: ...


class ReadinessService:
    """At most four outstanding probes, even if cancellation is ignored.

    A refresh returns at its deadline without waiting for cancellation. Superseded
    generations cannot publish. A hung role remains timeout until its probe exits.
    The injected source must yield; blocking runtime work is outside this contract.
    """

    def __init__(
        self,
        inventory: ComponentInventory,
        probe: ReadinessProbe,
        *,
        deadline: float = 1.0,
        max_age: float = 30.0,
        clock: Callable[[], float] = time.time,
    ):
        if any(not math.isfinite(v) or v <= 0 for v in (deadline, max_age)):
            raise ValueError("Deadline and freshness age must be finite and positive")
        if deadline > 30 or max_age > 3600:
            raise ValueError("Readiness bounds exceeded")
        self.inventory = inventory
        self.probe = probe
        self.deadline = deadline
        self.max_age = max_age
        self.clock = clock
        self.generation = 0
        self._observations: dict[ComponentRole, Observation] = {}
        self._pending: dict[ComponentRole, asyncio.Task[Observation]] = {}

    @property
    def rows(self) -> tuple[ComponentRow, ...]:
        return self.inventory.rows(
            self._observations, now=self.clock(), max_age=self.max_age
        )

    @property
    def outstanding_count(self) -> int:
        return sum(not task.done() for task in self._pending.values())

    def _terminal(self, role: ComponentRole, state: ReadinessState) -> Observation:
        return Observation(role, state, self.clock(), "readiness coordinator")

    @staticmethod
    def _consume(task: asyncio.Task[Observation]) -> None:
        # Consume late errors without publishing or logging service payloads.
        if not task.cancelled():
            task.exception()

    async def refresh(self) -> tuple[ComponentRow, ...]:
        """Observe all four roles concurrently under one absolute deadline."""
        self.generation += 1
        token = self.generation
        results: dict[ComponentRole, Observation] = {}
        jobs: dict[ComponentRole, asyncio.Task[Observation]] = {}
        for role in ComponentRole:
            previous = self._pending.get(role)
            if previous is not None and not previous.done():
                results[role] = self._terminal(role, ReadinessState.TIMEOUT)
                continue
            task = asyncio.create_task(self.probe.observe(role))
            task.add_done_callback(self._consume)
            self._pending[role] = task
            jobs[role] = task
        try:
            if jobs:
                await asyncio.wait(jobs.values(), timeout=self.deadline)
            for role, task in jobs.items():
                if not task.done():
                    task.cancel()
                    results[role] = self._terminal(role, ReadinessState.TIMEOUT)
                elif task.cancelled() or task.exception() is not None:
                    results[role] = self._terminal(role, ReadinessState.ERROR)
                else:
                    observation = task.result()
                    if (
                        not isinstance(observation, Observation)
                        or observation.role != role
                    ):
                        results[role] = self._terminal(role, ReadinessState.ERROR)
                    else:
                        results[role] = observation
        except asyncio.CancelledError:
            for task in jobs.values():
                if not task.done():
                    task.cancel()
            if token == self.generation:
                self.generation += 1
            raise
        if token == self.generation:
            self._observations = results
        return self.rows
