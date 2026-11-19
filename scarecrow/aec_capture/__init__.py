"""Signal-level echo-cancelled mic capture (Stage C, Step 3.2).

``EchoCancelledCapture`` duck-types the ``mic`` slot ``BatchCoordinator``
expects (``drain_to_silence``/``drain_buffer``/``buffer_seconds``) so it can
stand in for ``AudioRecorder`` on the STT path with zero coordinator changes
— see the Step 3.0 integration contract, §1
(``~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-stepC-integration-contract.md``).

Internally: a mic+tap CoreAudio aggregate
(``scarecrow.audio_tap.create_mic_tap_aggregate``, Step 3.1) feeds one
persistent WebRTC AEC3 ``AudioProcessingModule`` continuously, in the audio
callback's own cadence — 10ms frames, far-then-near, exactly as validated in
``benchmarks/aec_spike/aec3_ceiling.py``'s ``_run_apm`` and
``benchmarks/aec_spike/mic_tap_aggregate.py``'s ``run_aec``.

This module is inert until something constructs an ``EchoCancelledCapture``
and calls ``start()`` — nothing here runs by default. The app wires it into
the STT mic slot during recording startup.

INV-4 (never block recording): any failure to import ``livekit``, build the
mic+tap aggregate, or open the capture stream degrades this capture to dead
— ``is_alive`` False, ``drain_buffer``/``drain_to_silence`` return ``None``,
``start()`` never raises. The caller falls back to the raw ``AudioRecorder``.
"""

from __future__ import annotations

import atexit  # noqa: F401
import contextlib  # noqa: F401
import logging  # noqa: F401
import queue  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
import wave  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

import numpy as np  # noqa: F401

from scarecrow import config  # noqa: F401
from scarecrow.audio_tap import (  # noqa: F401
    create_mic_tap_aggregate,
    destroy_mic_tap_aggregate,
)
from scarecrow.audio_util import (  # noqa: F401
    ChunkBuffer,
    ResidualEchoReference,
    frame_rms,
)
from scarecrow.config import Config  # noqa: F401

from .capture import EchoCancelledCapture as EchoCancelledCapture
from .components import FarFrameSinkHolder as FarFrameSinkHolder
from .components import _StreamResampler as _StreamResampler
from .constants import _QUEUE_MAXSIZE as _QUEUE_MAXSIZE
from .constants import APM_SAMPLE_RATE as APM_SAMPLE_RATE
from .constants import FRAME_MS as FRAME_MS
from .constants import FRAME_SAMPLES as FRAME_SAMPLES
from .constants import STALENESS_THRESHOLD_SECONDS as STALENESS_THRESHOLD_SECONDS
from .constants import log as log
from .corpus import _CORPUS_OVERFLOW_WARN_EVERY as _CORPUS_OVERFLOW_WARN_EVERY
from .corpus import _CORPUS_QUEUE_MAXSIZE as _CORPUS_QUEUE_MAXSIZE
from .corpus import _corpus_sink_dir as _corpus_sink_dir
from .suspend import SuspendMixin as SuspendMixin

__all__ = [
    "APM_SAMPLE_RATE",
    "FRAME_MS",
    "FRAME_SAMPLES",
    "STALENESS_THRESHOLD_SECONDS",
    "_CORPUS_OVERFLOW_WARN_EVERY",
    "_CORPUS_QUEUE_MAXSIZE",
    "_QUEUE_MAXSIZE",
    "EchoCancelledCapture",
    "FarFrameSinkHolder",
    "SuspendMixin",
    "_StreamResampler",
    "_corpus_sink_dir",
    "log",
]
