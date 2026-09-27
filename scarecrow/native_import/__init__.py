"""Crash-safe import of immutable phone recording packages.

CloudKit transport stays in the native Mac process.  This module owns the
local trust boundary: validate staged bytes, make a canonical session visible
with one rename, journal its immutable identity, and retain the supervisor's
``.active`` marker until post-processing and every human decision are done.
"""

from __future__ import annotations

import hashlib  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import re  # noqa: F401
import shutil  # noqa: F401
import threading  # noqa: F401
import uuid  # noqa: F401
from collections.abc import Callable, Iterable  # noqa: F401
from contextlib import contextmanager  # noqa: F401
from dataclasses import dataclass  # noqa: F401
from datetime import UTC, datetime  # noqa: F401
from enum import StrEnum  # noqa: F401
from pathlib import Path  # noqa: F401

from scarecrow.session import PHASE_AWAITING_DECISION  # noqa: F401

from .commit import _IMPORT_THREAD_LOCK as _IMPORT_THREAD_LOCK
from .consumers import DurableChangeConsumer as DurableChangeConsumer
from .consumers import NativePostProcessingQueue as NativePostProcessingQueue
from .core import NativeImportStore as NativeImportStore
from .models import _KNOWN_EVENT_KINDS as _KNOWN_EVENT_KINDS
from .models import _LEGACY_EVENT_KIND_ALIASES as _LEGACY_EVENT_KIND_ALIASES
from .models import _SOURCE_ID_KEYS as _SOURCE_ID_KEYS
from .models import _TIMING_METADATA_KEYS as _TIMING_METADATA_KEYS
from .models import CANONICAL_EVENTS_NAME as CANONICAL_EVENTS_NAME
from .models import LEGACY_TRANSCRIPT_NAME as LEGACY_TRANSCRIPT_NAME
from .models import ChangeKind as ChangeKind
from .models import ImportResult as ImportResult
from .models import NativeImportContentError as NativeImportContentError
from .models import NativeImportError as NativeImportError
from .models import NativeImportRetryableIOError as NativeImportRetryableIOError
from .models import PhonePackage as PhonePackage
from .models import TerminalDisposition as TerminalDisposition
from .models import ZoneChange as ZoneChange
from .models import _atomic_json as _atomic_json
from .models import _canonical_event_json as _canonical_event_json
from .models import _canonical_json as _canonical_json
from .models import _fsync_directory as _fsync_directory
from .models import _known_event_kind as _known_event_kind
from .models import _sha256 as _sha256
from .models import _validate_event_metadata as _validate_event_metadata

__all__ = [
    "CANONICAL_EVENTS_NAME",
    "LEGACY_TRANSCRIPT_NAME",
    "_IMPORT_THREAD_LOCK",
    "_KNOWN_EVENT_KINDS",
    "_LEGACY_EVENT_KIND_ALIASES",
    "_SOURCE_ID_KEYS",
    "_TIMING_METADATA_KEYS",
    "ChangeKind",
    "DurableChangeConsumer",
    "ImportResult",
    "NativeImportContentError",
    "NativeImportError",
    "NativeImportRetryableIOError",
    "NativeImportStore",
    "NativePostProcessingQueue",
    "PhonePackage",
    "TerminalDisposition",
    "ZoneChange",
    "_atomic_json",
    "_canonical_event_json",
    "_canonical_json",
    "_fsync_directory",
    "_known_event_kind",
    "_sha256",
    "_validate_event_metadata",
]
