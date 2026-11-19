"""
Shared capture-executor primitives: owner protocol, resource view, annotation tags, and
the module logger.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from scarecrow.runtime_protocol import (
    RuntimeErrorCode,
)

log = logging.getLogger("scarecrow.capture_executor")

_SLOW_PAUSE_RESOURCE = 0.5
_SLOW_ACTIVE_LEASE = 0.5
_ACTIVE_LEASE_LOG_INTERVAL = 5.0


class RebuildGenerationGuard:
    """Compatibility epoch for the executor's legacy direct adapter calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0

    @property
    def current(self) -> int:
        with self._lock:
            return self._generation

    def advance(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def set(self, value: int) -> None:
        with self._lock:
            self._generation = int(value)

    def accepts(self, generation: int) -> bool:
        return generation == self.current


@dataclass(slots=True)
class _PreparedInputSwitch:
    """Replacement resources built off-lock and awaiting validation."""

    mic_recorder: object
    aec_capture: object | None
    actual_device_id: int
    retired_aec: object | None = None
    retired_recorder: object | None = None
    original_device_id: int | None = None
    original_device_name: str | None = None
    restore_segment: int = 0


ANNOTATION_TAGS: dict[str, str] = {
    "name": "NAME",
    "note": "NOTE",
    "context": "CONTEXT",
    "task": "TASK",
    "speaker": "SPEAKERS",
}
_COMMAND_FOR_TAG: dict[str, str] = {tag: kind for kind, tag in ANNOTATION_TAGS.items()}


def _annotation_snapshot_item(note: Mapping[str, object]) -> dict[str, object]:
    tag = str(note.get("tag", ""))
    return {
        "annotation_id": note.get("annotation_id"),
        "command": _COMMAND_FOR_TAG.get(tag, "note"),
        "tag": tag,
        "text": note.get("text", ""),
        "elapsed": note.get("elapsed", 0),
        "source": note.get("source", ""),
    }


def _null_speaker_recall() -> dict[str, object]:
    return {"hint": None, "prior_session": None}


@runtime_checkable
class CaptureOwner(Protocol):
    """Minimal lifecycle surface consumed by the runtime coordinator."""

    def start(self, payload: Mapping[str, object]) -> object: ...
    def pause(self) -> object: ...
    def resume(self) -> object: ...
    def stop(self) -> object: ...
    def discard(self) -> object: ...
    def append_annotation(
        self, kind: str, text: str, *, source: str, annotation_id: str | None = None
    ) -> object: ...
    def update_annotation(
        self, annotation_id: str, text: str, *, operation_id: str, source: str
    ) -> object: ...
    def delete_annotation(
        self, annotation_id: str, *, operation_id: str, source: str
    ) -> object: ...
    def annotation_snapshot(self) -> object: ...
    def recall_speaker_hint(self) -> object: ...
    def force_flush(self) -> object: ...
    def set_meeting_type(self, meeting_type: str) -> object: ...
    def set_muted(self, source: str, muted: bool) -> object: ...
    def set_gain(self, source: str, preset: str) -> object: ...
    def input_devices(self) -> object: ...
    def switch_input(self, device_id: int) -> object: ...


class RuntimeCommandError(RuntimeError):
    """Expected, typed command failure raised by the concrete executor."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CaptureResourceView:
    """Immutable live view of the handles owned by a capture executor."""

    generation: int = 0
    session: object | None = None
    session_id: str = ""
    segment: int = 0
    state: object = "empty"
    mic: object | None = None
    system: object | None = None
    aec: object | None = None
    aggregate: object | None = None
    topology: object | None = None
    mic_tap: object | None = None

    @property
    def is_live(self) -> bool:
        """Whether the view describes a live capture graph."""
        return getattr(self.state, "value", self.state) == "live"

    def as_dict(self) -> dict[str, object]:
        """Return a transport-safe diagnostic projection."""
        return {
            "generation": self.generation,
            "session_id": self.session_id,
            "segment": self.segment,
            "state": getattr(self.state, "value", self.state),
            "has_mic": self.mic is not None,
            "has_system": self.system is not None,
            "has_aec": self.aec is not None,
            "has_aggregate": self.aggregate is not None,
            "topology": self.topology,
        }


_UNSET = object()
