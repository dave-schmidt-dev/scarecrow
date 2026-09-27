"""Batch job execution and FIFO/result bookkeeping.

``BatchJobLedger`` owns executor, source slots, and future ordering. The
private coordinator engine owns submission, result fencing, loss accounting,
and shutdown; VAD/drain/window policy is supplied by
``BatchDrainPolicyMixin`` from :mod:`scarecrow.batch_policy`.
"""

from __future__ import annotations

import functools  # noqa: F401
import logging  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable, Iterable  # noqa: F401
from concurrent.futures import Future, ThreadPoolExecutor  # noqa: F401
from concurrent.futures import TimeoutError as FuturesTimeoutError  # noqa: F401
from dataclasses import dataclass  # noqa: F401
from typing import TYPE_CHECKING, ClassVar  # noqa: F401

import numpy as np  # noqa: F401

from scarecrow.batch_policy import (
    BatchCircuitBreakerPolicy,  # noqa: F401
    BatchDrainPolicyMixin,  # noqa: F401
    BatchGatePolicy,  # noqa: F401
    BatchWindowPolicy,  # noqa: F401
)

from .core import _BatchCoordinatorCore as _BatchCoordinatorCore
from .models import BatchCoordinatorBindings as BatchCoordinatorBindings
from .models import BatchLossLedger as BatchLossLedger
from .models import BatchLossSnapshot as BatchLossSnapshot
from .models import BatchSnapshot as BatchSnapshot
from .state import _SLOW_CAPTURE_SUBMIT as _SLOW_CAPTURE_SUBMIT
from .state import _SLOW_RESULT_DELIVERY as _SLOW_RESULT_DELIVERY
from .state import _SLOW_STT_QUEUE as _SLOW_STT_QUEUE
from .state import BatchJobLedger as BatchJobLedger
from .state import log as log

__all__ = [
    "_SLOW_CAPTURE_SUBMIT",
    "_SLOW_RESULT_DELIVERY",
    "_SLOW_STT_QUEUE",
    "BatchCoordinatorBindings",
    "BatchJobLedger",
    "BatchLossLedger",
    "BatchLossSnapshot",
    "BatchSnapshot",
    "_BatchCoordinatorCore",
    "__all__",
    "log",
]


__all__ = [
    "BatchCoordinatorBindings",
    "BatchJobLedger",
    "BatchLossLedger",
    "BatchLossSnapshot",
    "BatchSnapshot",
    "_BatchCoordinatorCore",
]
