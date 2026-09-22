"""Shared prepare/commit/rollback primitives for device rebuilds.

This module is deliberately hardware-agnostic.  Adapters supply the blocking
prepare callback and the resources contained in its result; the transaction
only decides whether those prepared resources remain owned by the live graph
or must be closed.  Admission and generation still belong to
``RuntimeCoordinator``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PreparedDeviceResources:
    """Optional capture resources produced by one device rebuild."""

    mic_recorder: object | None = None
    sys_capture: object | None = None
    aec_capture: object | None = None
    aggregate: object | None = None
    device_id: int | None = None
    topology: object | None = None

    def resources(self) -> tuple[object, ...]:
        """Return unique closeable resources in teardown order."""
        result: list[object] = []
        for resource in (
            self.mic_recorder,
            self.sys_capture,
            self.aec_capture,
            self.aggregate,
        ):
            if resource is not None and resource not in result:
                result.append(resource)
        return tuple(result)


BuiltDeviceResources = PreparedDeviceResources


class DeviceRebuildStaleError(RuntimeError):
    """A prepared device graph no longer owns the current lease."""


ResourceExtractor = Callable[[object], Iterable[object]]


class DeviceRebuildTransaction:
    """Prepare a device graph, then commit or close it exactly once."""

    def __init__(
        self,
        *,
        prepare: Callable[[], object],
        resources: ResourceExtractor | None = None,
        label: str = "device rebuild",
    ) -> None:
        self._prepare = prepare
        self._resources = resources or self._default_resources
        self.label = label
        self.prepared: object | None = None
        self._prepared_once = False
        self.committed = False
        self.rolled_back = False

    @staticmethod
    def _default_resources(result: object) -> Iterable[object]:
        if isinstance(result, PreparedDeviceResources):
            return result.resources()
        return (
            getattr(result, name, None)
            for name in (
                "mic_recorder",
                "sys_capture",
                "aec_capture",
                "aggregate",
            )
        )

    def prepare(self) -> object:
        """Run the blocking prepare callback without publishing resources."""
        if self.committed:
            raise RuntimeError(f"{self.label} cannot prepare after commit")
        if self.rolled_back:
            raise RuntimeError(f"{self.label} cannot prepare after rollback")
        self.prepared = self._prepare()
        self._prepared_once = True
        return self.prepared

    def commit(self) -> object:
        """Transfer prepared resources to the caller's live graph."""
        if not self._prepared_once:
            raise RuntimeError(f"{self.label} cannot commit before prepare")
        if self.rolled_back:
            raise RuntimeError(f"{self.label} cannot commit after rollback")
        self.committed = True
        return self.prepared

    def rollback(self) -> None:
        """Close every prepared resource unless ownership already transferred."""
        if self.committed or self.rolled_back:
            return
        self.rolled_back = True
        if self.prepared is None:
            return
        seen: set[int] = set()
        for resource in self._resources(self.prepared):
            if resource is None or id(resource) in seen:
                continue
            seen.add(id(resource))
            close = getattr(resource, "stop", None)
            if not callable(close):
                close = getattr(resource, "close", None)
            if not callable(close):
                continue
            try:
                close()
            except Exception:
                log.exception("Failed to roll back %s resource", self.label)


__all__ = [
    "BuiltDeviceResources",
    "DeviceRebuildStaleError",
    "DeviceRebuildTransaction",
    "PreparedDeviceResources",
]
