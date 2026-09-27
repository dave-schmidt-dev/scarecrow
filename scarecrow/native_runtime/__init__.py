"""Headless Scarecrow runtime shared by the TUI and native bridge.

The Textual application and the native macOS shell are presentation layers.
This module owns the small, thread-safe command/event boundary between them:
one capture owner, typed lifecycle commands, bounded live events, and typed
speaker/summary/task decisions.  Hardware is deliberately injected so this
module can be tested without a microphone, terminal, or speech model.
"""

from __future__ import annotations

import contextlib  # noqa: F401
import logging  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from collections import deque  # noqa: F401
from collections.abc import Callable, Mapping  # noqa: F401
from dataclasses import replace  # noqa: F401

from scarecrow.capture_executor import (
    ANNOTATION_TAGS,  # noqa: F401
    CaptureOwner,  # noqa: F401
    HeadlessCaptureExecutor,  # noqa: F401
    RuntimeCommandError,  # noqa: F401
    _null_speaker_recall,  # noqa: F401
    _PreparedInputSwitch,  # noqa: F401 - compatibility import path
)
from scarecrow.capture_lifecycle import (
    CaptureLifecycle,  # noqa: F401
    OperationHandle,  # noqa: F401
    OperationKind,  # noqa: F401
    OperationOutcome,  # noqa: F401
    OperationToken,  # noqa: F401
)
from scarecrow.decision_runtime import (
    DecisionAdapter,  # noqa: F401
    DurableDecisionAdapter,  # noqa: F401 - compatibility import path
    QueueDecisionAdapter,  # noqa: F401
    TUIDecisionAdapter,  # noqa: F401 - legacy import path for TUI callers
)
from scarecrow.runtime_protocol import (
    DEFAULT_EVENT_CAPACITY,  # noqa: F401
    MAX_DECISION_WAIT_SECONDS,  # noqa: F401
    CommandName,  # noqa: F401
    DecisionKind,  # noqa: F401
    DecisionRequest,  # noqa: F401
    DecisionResult,  # noqa: F401
    EventName,  # noqa: F401
    RuntimeCommand,  # noqa: F401
    RuntimeErrorCode,  # noqa: F401
    RuntimeEvent,  # noqa: F401
    RuntimeResponse,  # noqa: F401
    RuntimeState,  # noqa: F401
    _bounded_text,  # noqa: F401
    _request_id,  # noqa: F401
)

from .core import RuntimeCoordinator as RuntimeCoordinator
from .primitives import _SOURCE_LABELS as _SOURCE_LABELS
from .primitives import EventBuffer as EventBuffer
from .primitives import NullCaptureOwner as NullCaptureOwner
from .primitives import ScarecrowHeadlessCaptureOwner as ScarecrowHeadlessCaptureOwner
from .primitives import WriterLease as WriterLease
from .primitives import _attempted_command as _attempted_command
from .primitives import log as log

__all__ = [
    "_SOURCE_LABELS",
    "EventBuffer",
    "HeadlessRuntime",
    "NativeRuntime",
    "NullCaptureOwner",
    "RuntimeCoordinator",
    "RuntimeOwner",
    "ScarecrowHeadlessCaptureOwner",
    "WriterLease",
    "_attempted_command",
    "log",
]


# Names used by the bridge and by older integration callers.  Keeping aliases
# makes the extraction additive while the TUI and Swift client migrate.
NativeRuntime = RuntimeCoordinator
HeadlessRuntime = RuntimeCoordinator
RuntimeOwner = RuntimeCoordinator
