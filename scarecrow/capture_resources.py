"""Immutable capture-resource projections shared by lifecycle adapters.

The resource executor owns the live objects; this module only provides the
small snapshot and quarantine vocabulary the lifecycle owner can exchange
with adapters without exposing mutable capture state.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic


class ResourceState(StrEnum):
    """Lifecycle disposition of a resource graph."""

    EMPTY = "empty"
    PREPARED = "prepared"
    LIVE = "live"
    CLOSED = "closed"
    QUARANTINED = "quarantined"


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    """Read-only projection of the committed capture graph."""

    generation: int = 0
    session_id: str = ""
    segment: int = 0
    state: ResourceState = ResourceState.EMPTY
    mic: object | None = None
    system: object | None = None
    aec: object | None = None
    aggregate: object | None = None
    topology: object | None = None
    quarantined: tuple[str, ...] = ()
    captured_at: float = field(default_factory=monotonic)

    @property
    def is_live(self) -> bool:
        """Whether this snapshot describes a committed live graph."""
        return self.state is ResourceState.LIVE

    def as_dict(self) -> dict[str, object]:
        """Return a transport-safe diagnostic projection."""
        return {
            "generation": self.generation,
            "session_id": self.session_id,
            "segment": self.segment,
            "state": self.state.value,
            "has_mic": self.mic is not None,
            "has_system": self.system is not None,
            "has_aec": self.aec is not None,
            "has_aggregate": self.aggregate is not None,
            "topology": self.topology,
            "quarantined": list(self.quarantined),
            "captured_at": self.captured_at,
        }


@dataclass(frozen=True, slots=True)
class QuarantinedResource:
    """A resource whose closed state could not be proven by its deadline."""

    name: str
    resource: object | None = None
    operation_id: str = ""
    generation: int = 0
    reason: str = ""
    quarantined_at: float = field(default_factory=monotonic)


class ResourceGraph:
    """Small owner-side holder for one committed and prepared projection."""

    def __init__(self) -> None:
        self._snapshot = ResourceSnapshot()
        self._prepared: dict[str, object] = {}
        self._quarantined: dict[str, QuarantinedResource] = {}

    @property
    def snapshot(self) -> ResourceSnapshot:
        """Return the latest immutable committed snapshot."""
        return self._snapshot

    def commit(self, snapshot: ResourceSnapshot) -> ResourceSnapshot:
        """Publish one committed snapshot and return it."""
        self._snapshot = snapshot
        return snapshot

    def prepare(self, operation_id: str, resources: object) -> None:
        """Hold operation-local resources without changing the live graph."""
        self._prepared[operation_id] = resources

    def prepared(self, operation_id: str) -> object | None:
        """Return operation-local resources, if any."""
        return self._prepared.get(operation_id)

    def release_prepared(self, operation_id: str) -> object | None:
        """Forget operation-local resources after commit or rollback."""
        return self._prepared.pop(operation_id, None)

    def quarantine(
        self,
        name: str,
        *,
        resource: object | None = None,
        operation_id: str = "",
        generation: int = 0,
        reason: str = "",
    ) -> QuarantinedResource:
        """Retain a resource whose closure is not proven."""
        item = QuarantinedResource(
            name=name,
            resource=resource,
            operation_id=operation_id,
            generation=generation,
            reason=reason,
        )
        self._quarantined[name] = item
        return item

    def quarantined(self) -> Mapping[str, QuarantinedResource]:
        """Return a read-only copy of quarantined resources."""
        return dict(self._quarantined)


__all__ = [
    "CaptureResourceSnapshot",
    "QuarantinedResource",
    "ResourceGraph",
    "ResourceSnapshot",
    "ResourceState",
]

# Descriptive alias retained for callers that spell out the capture domain.
CaptureResourceSnapshot = ResourceSnapshot
