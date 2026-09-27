"""Session management — timestamped directories and transcript files."""

from __future__ import annotations

import contextlib  # noqa: F401
import fcntl  # noqa: F401
import json  # noqa: F401
import logging  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import struct  # noqa: F401
import threading  # noqa: F401
from datetime import datetime  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

import psutil  # noqa: F401

from .active_marker import _PHASE_LABELS as _PHASE_LABELS
from .active_marker import PHASE_AWAITING_DECISION as PHASE_AWAITING_DECISION
from .active_marker import PHASE_COMPRESS as PHASE_COMPRESS
from .active_marker import PHASE_DIARIZE as PHASE_DIARIZE
from .active_marker import PHASE_REVIEW as PHASE_REVIEW
from .active_marker import PHASE_SUMMARIZE as PHASE_SUMMARIZE
from .active_marker import PID_START_GRACE_SECONDS as PID_START_GRACE_SECONDS
from .active_marker import _atomic_active_marker as _atomic_active_marker
from .active_marker import _this_process_create_time as _this_process_create_time
from .active_marker import describe_interruption as describe_interruption
from .active_marker import find_interrupted_sessions as find_interrupted_sessions
from .active_marker import read_active_marker as read_active_marker
from .active_marker import session_awaits_decision as session_awaits_decision
from .active_marker import session_is_live as session_is_live
from .audio_layout import durable_wav_capture_layout as durable_wav_capture_layout
from .audio_layout import log as log
from .audio_layout import resolve_audio_path as resolve_audio_path
from .audio_layout import segment_wav_is_incomplete as segment_wav_is_incomplete
from .audio_layout import (
    wav_is_durably_closed_and_readable as wav_is_durably_closed_and_readable,
)
from .core import Session as Session

__all__ = [
    "PHASE_AWAITING_DECISION",
    "PHASE_COMPRESS",
    "PHASE_DIARIZE",
    "PHASE_REVIEW",
    "PHASE_SUMMARIZE",
    "PID_START_GRACE_SECONDS",
    "_PHASE_LABELS",
    "Session",
    "_atomic_active_marker",
    "_this_process_create_time",
    "describe_interruption",
    "durable_wav_capture_layout",
    "find_interrupted_sessions",
    "log",
    "read_active_marker",
    "resolve_audio_path",
    "segment_wav_is_incomplete",
    "session_awaits_decision",
    "session_is_live",
    "wav_is_durably_closed_and_readable",
]
