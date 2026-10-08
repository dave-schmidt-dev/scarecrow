"""Shared native segment rotation transaction primitives."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(slots=True)
class BuiltRecorders:
    """Prepared replacement resources for one segment."""

    mic_recorder: object | None
    sys_capture: object | None


RotationWorker = Callable[..., BuiltRecorders]


class RotationStaleError(RuntimeError):
    """A prepared rotation no longer owns the current lifecycle lease."""


class RotationTransaction:
    """Prepare, commit, or roll back one segment replacement.

    The transaction deliberately does not own presentation state.  Adapters
    provide the worker body and perform their surface-specific atomic swap
    while holding their owner lock or event-loop turn.
    """

    def __init__(
        self,
        *,
        old_mic_recorder: object | None,
        old_sys_capture: object | None,
        worker: RotationWorker,
        next_segment: int,
        mic_device_id: int | None,
    ) -> None:
        self.old_mic_recorder = old_mic_recorder
        self.old_sys_capture = old_sys_capture
        self._worker = worker
        self.next_segment = next_segment
        self.mic_device_id = mic_device_id
        self.prepared: BuiltRecorders | None = None
        self.committed = False
        self.rolled_back = False

    def prepare(self) -> BuiltRecorders:
        """Stop the outgoing mic and build the replacement resources."""
        self.prepared = self._worker(
            self.old_mic_recorder,
            self.old_sys_capture,
            self.next_segment,
            self.mic_device_id,
        )
        return self.prepared

    def commit(self) -> BuiltRecorders:
        """Mark prepared resources as owned by the committed graph."""
        if self.prepared is None:
            raise RuntimeError("rotation cannot commit before prepare")
        if self.rolled_back:
            raise RuntimeError("rotation cannot commit after rollback")
        self.committed = True
        return self.prepared

    def rollback(self) -> None:
        """Stop every replacement resource not transferred by commit."""
        if self.committed or self.rolled_back:
            return
        self.rolled_back = True
        prepared = self.prepared
        if prepared is None:
            return
        for name, resource in (
            ("mic", prepared.mic_recorder),
            ("system", prepared.sys_capture),
        ):
            stop = getattr(resource, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    log.exception("Failed to roll back %s rotation resource", name)


def finalize_rotation_worker(
    old_mic_recorder: object | None,
    old_sys_capture: object | None,
    build_recorders: Callable[..., tuple[object | None, object | None]],
    next_seg: int,
    mic_device_id: int | None,
) -> BuiltRecorders:
    """Run the blocking prepare half of a segment rotation."""
    if old_mic_recorder:
        try:
            old_mic_recorder.stop()
        except Exception:
            log.exception("Failed to stop mic recorder during rotation")
    mic_recorder, sys_capture = build_recorders(next_seg, mic_device_id=mic_device_id)
    return BuiltRecorders(mic_recorder=mic_recorder, sys_capture=sys_capture)


__all__ = [
    "BuiltRecorders",
    "RotationStaleError",
    "RotationTransaction",
    "finalize_rotation_worker",
]
