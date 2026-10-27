"""
Null capture owner, bounded event buffer, writer lease, and shared dispatch constants.
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Mapping

from scarecrow.capture_executor import (
    HeadlessCaptureExecutor,
    _null_speaker_recall,
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_executor.controls import CaptureControlsMixin
from scarecrow.decision_runtime import (
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
)
from scarecrow.runtime_protocol import (
    DEFAULT_EVENT_CAPACITY,
    EventName,
    RuntimeCommand,
    RuntimeEvent,
)

log = logging.getLogger("scarecrow.native_runtime")


def _attempted_command(command: object) -> str:
    """The command name a rejected frame claimed to be, or "".

    Reported verbatim rather than validated: an unroutable error should still
    be attributable to whatever the sender said it was sending.
    """
    if isinstance(command, RuntimeCommand):
        return command.name.value
    if isinstance(command, Mapping):
        raw = command.get("command", command.get("name"))
        if isinstance(raw, str):
            return raw.strip()[:64]
    return ""


#: Operator-facing names for the two capture sources, matching the TUI's mute
#: and gain banners.
_SOURCE_LABELS: dict[str, str] = {"mic": "Mic", "sys": "System audio"}


class NullCaptureOwner(CaptureControlsMixin):
    """Safe default used by protocol tests and status-only clients."""

    skip_summary: bool = False
    word_count: int = 0

    def __init__(self, *, preferences_store=None, app_inventory=None) -> None:
        self._init_capture_controls(preferences_store, app_inventory)

    def start(self, payload: Mapping[str, object]) -> object:
        return None

    def pause(self) -> object:
        return None

    def resume(self) -> object:
        return None

    def stop(self) -> object:
        return None

    def discard(self) -> object:
        return None

    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object:
        return {
            "kind": kind,
            "text": text,
            "source": source,
            "annotation_id": annotation_id,
        }

    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "text": text,
            "source": source,
        }

    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object:
        return {
            "annotation_id": annotation_id,
            "operation_id": operation_id,
            "source": source,
        }

    def recall_speaker_hint(self) -> object:
        return _null_speaker_recall()

    def force_flush(self) -> object:
        return None

    def set_meeting_type(self, meeting_type: str) -> object:
        return {"meeting_type": meeting_type}

    def set_muted(self, source: str, muted: bool) -> object:
        return {"source": source, "muted": muted}

    def set_gain(self, source: str, preset: str) -> object:
        return {"source": source, "preset": preset}

    def input_devices(self) -> object:
        return []

    def switch_input(self, device_id: int) -> object:
        return {"device_id": device_id}


ScarecrowHeadlessCaptureOwner = HeadlessCaptureExecutor


class EventBuffer:
    """Bounded event buffer with meter coalescing and visible overflow."""

    def __init__(self, capacity: int = DEFAULT_EVENT_CAPACITY) -> None:
        if capacity < 4:
            raise ValueError("event capacity must be at least 4")
        self.capacity = capacity
        self._events: deque[RuntimeEvent] = deque()
        self._lock = threading.Lock()
        self.dropped = 0

    def publish(self, event: RuntimeEvent) -> None:
        with self._lock:
            if event.name is EventName.METER:
                # Keep only the newest meter event; a slow native view must not
                # retain hundreds of stale samples.
                self.dropped += sum(
                    item.name is EventName.METER for item in self._events
                )
                self._events = deque(
                    item for item in self._events if item.name is not EventName.METER
                )
            while len(self._events) >= self.capacity:
                removable = next(
                    (item for item in self._events if item.name is EventName.METER),
                    None,
                )
                if removable is None:
                    removable = self._events[0]
                self._events.remove(removable)
                self.dropped += 1
            self._events.append(event)

    def drain(self, limit: int | None = None) -> list[RuntimeEvent]:
        with self._lock:
            if limit is None or limit < 0:
                limit = len(self._events)
            result: list[RuntimeEvent] = []
            while self._events and len(result) < limit:
                result.append(self._events.popleft())
            return result

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


class WriterLease:
    """Single-writer token shared by adapters in one process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: str | None = None

    @property
    def owner(self) -> str | None:
        with self._lock:
            return self._owner

    def acquire(self, owner: str) -> None:
        with self._lock:
            if self._owner is not None and self._owner != owner:
                raise RuntimeError(f"capture writer is owned by {self._owner}")
            self._owner = owner

    def release(self, owner: str) -> None:
        with self._lock:
            if self._owner == owner:
                self._owner = None
