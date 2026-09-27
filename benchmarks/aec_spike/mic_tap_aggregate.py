#!/usr/bin/env python3
"""Mic + Process-Tap-in-one-aggregate spike -- Stage C / Step 2, Signal-Level AEC plan.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Stage C - Step 2) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.7 "Stage C fallback").

Topology under test: put the built-in microphone (near-end) AND a global
system-audio Process Tap (far-end reference) into ONE private CoreAudio
aggregate device, with the mic as the clock master
(`kAudioAggregateDeviceMainSubDeviceKey`) and the tap drift-compensated
(`kAudioSubTapDriftCompensationKey=1`), so a single `sounddevice.InputStream`
opened on the aggregate delivers mic + tap frame-locked -- no separate
PortAudio-clocked mic stream and CoreAudio-clocked tap stream to drift apart.
`aec3_ceiling.py` (Stage C / Step 1) measured a stable ~-1020ppm clock-rate
mismatch between those two independently-clocked paths on this machine; that
mismatch is exactly what this aggregate is meant to eliminate structurally,
by construction, rather than by post-hoc drift correction.

No published example of a mic-plus-process-tap-in-one-aggregate exists (the
only public examples tap-only or pair a tap with an *output* device). So the
first and only question Phase A (the `probe` subcommand) exists to answer:
does it instantiate, and does it deliver audio at the labeled rate with the
expected channel layout? Phase A is headless and safe to run immediately --
no speaker playback required, System Audio Recording permission is already
granted to this app.

Phase B (`drift`, `aec`) needs far-end audio actually playing over the
speakers, which is owner-gated -- both subcommands are implemented below
(not stubs) but are not run as part of this spike; the owner runs them
separately once Phase A's result is in.

Reuse: CoreAudio/CoreFoundation primitives come from `scarecrow._coreaudio`
(read-only import, mirrors `scarecrow/audio_tap.py`'s own pattern exactly
for the Process Tap half). Phase B's transcription/AEC3 plumbing reuses
helpers from the sibling `measure.py` and `aec3_ceiling.py` spike scripts
(same directory -- see each subcommand's docstring for exactly what's
imported and why).

Run contract:
    uv run --with sounddevice --with numpy python \\
        benchmarks/aec_spike/mic_tap_aggregate.py probe [--duration SECONDS]
    uv run --with sounddevice --with numpy --with livekit python \\
        benchmarks/aec_spike/mic_tap_aggregate.py drift --duration 30
    uv run --with sounddevice --with numpy --with livekit python \\
        benchmarks/aec_spike/mic_tap_aggregate.py aec --duration 30

`--help` completes before any CoreAudio/sounddevice/scarecrow import -- see
the deferred imports throughout this module (mirrors measure.py's and
aec3_ceiling.py's own discipline).

CR-1 (hard safety rule): this script's stdout/log output is METRICS ONLY --
sample rates, channel counts, RMS values, bleed-line COUNTS. It never
prints, logs, or returns transcribed text. `probe` never writes a file at
all (kept in memory); if `drift`/`aec` ever need evidence output, it must go
under the gitignored `benchmarks/aec_spike/evidence/` directory only.

Known hazard (see `scarecrow/audio_tap.py:186-188`): an aggregate built with
an *output* device as a sub-device has previously reported 48kHz but
DELIVERED at ~16kHz (a 3x rate mismatch) once opened via sounddevice. This
spike adds an *input* mic sub-device instead, which is a different code path
in CoreAudio's aggregate implementation, but the same failure mode could
recur. `probe` guards against this explicitly: it measures the actual
delivered frame rate (frames captured / wall-clock elapsed) rather than
trusting the device's reported nominal rate.
"""

from __future__ import annotations

import argparse  # noqa: F401
import atexit  # noqa: F401
import contextlib  # noqa: F401
import logging  # noqa: F401
import time  # noqa: F401
import uuid  # noqa: F401
from dataclasses import dataclass  # noqa: F401

import numpy as np  # noqa: F401
from _mic_tap_aggregate.aec import run_aec as run_aec
from _mic_tap_aggregate.capture import _capture as _capture
from _mic_tap_aggregate.cli import build_arg_parser as build_arg_parser
from _mic_tap_aggregate.cli import main as main
from _mic_tap_aggregate.constants import (
    DEFAULT_PHASE_B_DURATION_S as DEFAULT_PHASE_B_DURATION_S,
)
from _mic_tap_aggregate.constants import LOG as LOG
from _mic_tap_aggregate.constants import MIC_CHANNELS_EXPECTED as MIC_CHANNELS_EXPECTED
from _mic_tap_aggregate.constants import MIC_UID_DEFAULT as MIC_UID_DEFAULT
from _mic_tap_aggregate.constants import PROBE_DURATION_S as PROBE_DURATION_S
from _mic_tap_aggregate.constants import (
    RATE_TOLERANCE_FRACTION as RATE_TOLERANCE_FRACTION,
)
from _mic_tap_aggregate.constants import TARGET_BUFFER_FRAMES as TARGET_BUFFER_FRAMES
from _mic_tap_aggregate.constants import TARGET_SAMPLE_RATE as TARGET_SAMPLE_RATE
from _mic_tap_aggregate.drift import _fit_drift_ppm as _fit_drift_ppm
from _mic_tap_aggregate.drift import _sliding_lag_series as _sliding_lag_series
from _mic_tap_aggregate.drift import run_drift as run_drift
from _mic_tap_aggregate.handle import MicTapHandle as MicTapHandle
from _mic_tap_aggregate.handle import _active_handle as _active_handle
from _mic_tap_aggregate.handle import _atexit_cleanup as _atexit_cleanup
from _mic_tap_aggregate.handle import _find_device_by_uid as _find_device_by_uid
from _mic_tap_aggregate.handle import _find_sounddevice_index as _find_sounddevice_index
from _mic_tap_aggregate.handle import build_mic_tap_aggregate as build_mic_tap_aggregate
from _mic_tap_aggregate.handle import (
    destroy_mic_tap_aggregate as destroy_mic_tap_aggregate,
)
from _mic_tap_aggregate.probe import run_probe as run_probe

__all__ = [
    "DEFAULT_PHASE_B_DURATION_S",
    "LOG",
    "MIC_CHANNELS_EXPECTED",
    "MIC_UID_DEFAULT",
    "PROBE_DURATION_S",
    "RATE_TOLERANCE_FRACTION",
    "TARGET_BUFFER_FRAMES",
    "TARGET_SAMPLE_RATE",
    "MicTapHandle",
    "_active_handle",
    "_atexit_cleanup",
    "_capture",
    "_find_device_by_uid",
    "_find_sounddevice_index",
    "_fit_drift_ppm",
    "_sliding_lag_series",
    "build_arg_parser",
    "build_mic_tap_aggregate",
    "destroy_mic_tap_aggregate",
    "main",
    "run_aec",
    "run_drift",
    "run_probe",
]


if __name__ == "__main__":
    raise SystemExit(main())
