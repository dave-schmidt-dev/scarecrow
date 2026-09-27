"""Resource-execution contract for the shared capture lifecycle owner."""

from __future__ import annotations

import contextlib  # noqa: F401
import functools  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import os  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from collections.abc import Callable, Mapping  # noqa: F401
from concurrent.futures import Future  # noqa: F401
from dataclasses import dataclass, replace  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING, Protocol, runtime_checkable  # noqa: F401

from scarecrow.aec_recovery import (
    AECObservation,  # noqa: F401
    AECRecoveryDecision,  # noqa: F401
    AECRecoveryOutcome,  # noqa: F401
    AECRecoveryPolicy,  # noqa: F401
)
from scarecrow.annotations import active_annotations, project_annotations  # noqa: F401
from scarecrow.capture_aec import (  # noqa: F401
    AECReplacementTransaction,
    prepare_aec_replacement,
)
from scarecrow.capture_devices import DeviceRebuildTransaction  # noqa: F401
from scarecrow.capture_factories import CaptureFactories  # noqa: F401
from scarecrow.capture_lifecycle import OperationKind, OperationToken  # noqa: F401
from scarecrow.capture_resources import (  # noqa: F401
    ResourceGraph,
    ResourceSnapshot,
    ResourceState,
)
from scarecrow.decision_runtime import DurableDecisionAdapter  # noqa: F401
from scarecrow.runtime_protocol import (
    PROCESSING_CONTROL_FILENAME,  # noqa: F401
    DecisionRequest,  # noqa: F401
    RuntimeErrorCode,  # noqa: F401
)
from scarecrow.session import (
    PHASE_AWAITING_DECISION,  # noqa: F401
    Session,  # noqa: F401
    durable_wav_capture_layout,  # noqa: F401
    read_active_marker,  # noqa: F401
)

from .base import CaptureExecutor as CaptureExecutor
from .core import HeadlessCaptureExecutor as HeadlessCaptureExecutor
from .primitives import _ACTIVE_LEASE_LOG_INTERVAL as _ACTIVE_LEASE_LOG_INTERVAL
from .primitives import _COMMAND_FOR_TAG as _COMMAND_FOR_TAG
from .primitives import _SLOW_ACTIVE_LEASE as _SLOW_ACTIVE_LEASE
from .primitives import _SLOW_PAUSE_RESOURCE as _SLOW_PAUSE_RESOURCE
from .primitives import _UNSET as _UNSET
from .primitives import ANNOTATION_TAGS as ANNOTATION_TAGS
from .primitives import CaptureOwner as CaptureOwner
from .primitives import CaptureResourceView as CaptureResourceView
from .primitives import RebuildGenerationGuard as RebuildGenerationGuard
from .primitives import RuntimeCommandError as RuntimeCommandError
from .primitives import _annotation_snapshot_item as _annotation_snapshot_item
from .primitives import _null_speaker_recall as _null_speaker_recall
from .primitives import _PreparedInputSwitch as _PreparedInputSwitch
from .primitives import log as log

__all__ = [
    "ANNOTATION_TAGS",
    "_ACTIVE_LEASE_LOG_INTERVAL",
    "_COMMAND_FOR_TAG",
    "_SLOW_ACTIVE_LEASE",
    "_SLOW_PAUSE_RESOURCE",
    "_UNSET",
    "CaptureExecutor",
    "CaptureOwner",
    "CaptureResourceView",
    "HeadlessCaptureExecutor",
    "RebuildGenerationGuard",
    "RuntimeCommandError",
    "_PreparedInputSwitch",
    "__all__",
    "_annotation_snapshot_item",
    "_null_speaker_recall",
    "log",
]


__all__ = [
    "CaptureExecutor",
    "CaptureOwner",
    "HeadlessCaptureExecutor",
    "RebuildGenerationGuard",
    "RuntimeCommandError",
]
