"""Batch VAD, gate, window, and circuit policy.

The pure policy objects expose decisions without owning executor state. The
``BatchDrainPolicyMixin`` keeps recorder-facing drain orchestration beside
those decisions and calls the job engine through its narrow private hooks.
"""

from __future__ import annotations

import logging  # noqa: F401
from collections.abc import Callable  # noqa: F401
from dataclasses import dataclass  # noqa: F401
from typing import TYPE_CHECKING, Any  # noqa: F401

import numpy as np  # noqa: F401

from .core import BatchDrainPolicyMixin as BatchDrainPolicyMixin
from .policies import BatchCircuitBreakerPolicy as BatchCircuitBreakerPolicy
from .policies import BatchGatePolicy as BatchGatePolicy
from .policies import BatchMicDrainEnergySummary as BatchMicDrainEnergySummary
from .policies import BatchSpeechProfile as BatchSpeechProfile
from .policies import BatchWindowPolicy as BatchWindowPolicy
from .policies import log as log

__all__ = [
    "BatchCircuitBreakerPolicy",
    "BatchDrainPolicyMixin",
    "BatchGatePolicy",
    "BatchMicDrainEnergySummary",
    "BatchSpeechProfile",
    "BatchWindowPolicy",
    "__all__",
    "log",
]


__all__ = [
    "BatchCircuitBreakerPolicy",
    "BatchDrainPolicyMixin",
    "BatchGatePolicy",
    "BatchMicDrainEnergySummary",
    "BatchSpeechProfile",
    "BatchWindowPolicy",
]
