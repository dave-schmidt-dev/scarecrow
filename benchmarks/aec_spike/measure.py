#!/usr/bin/env python3
"""AEC spike measurement runner -- Tasks 1.2 (ducking/K-1) and 1.3 (bleed/K-3).

THROWAWAY SPIKE. Not part of the scarecrow production package. Full context:
TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Tasks 1.2/1.3) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.5 "1.2 Ducking measurement" / "1.3 Bleed attenuation protocol").

This script automates the *scriptable* half of each measurement protocol. It
deliberately does NOT automate two things that need a human:

  * Task 1.2's listen-back is CO-PRIMARY (CR-10) -- an RMS delta alone cannot
    prove "sounds clean to the owner's ear". The `ducking` subcommand's
    PASS-hint always says so.
  * Task 1.3's double-talk check (K-6, a 10-sentence scripted read against
    live playback) needs a human voice in the loop. It is NOT implemented
    here (YAGNI -- out of scope for this runner; see plan Task 1.3). Only the
    sys-only bleed line-count (K-3) is automated.

Run contract:
    uv run --with pyobjc-framework-AVFoundation \\
        benchmarks/aec_spike/measure.py <ducking|bleed> [args]

`--help` (top-level and per-subcommand) completes before any AVAudioEngine
construction, microphone access, CoreAudio library load, or STT-daemon
contact -- see the deferred imports throughout this module. This mirrors
vpio_capture_spike.py's discipline exactly (see that module's docstring).

Building blocks (StreamHealth, RmsAccumulator, _wav_writer_thread,
_setup_vpio, _make_vpio_tap, _setup_raw_stream's raw-config constants,
_make_raw_callback) are imported from vpio_capture_spike.py (Task 1.1,
already verified on this machine) rather than copy-pasted -- see the
"reuse, not clone" note by each import use below for the one place this
runner deliberately does NOT call a harness function verbatim.

CR-1 (hard safety rule): this script's own stdout/log output is METRICS AND
VERDICTS ONLY -- never transcript text, never PHI. Captured audio is written
only under the gitignored evidence/ subdirectory (benchmarks/aec_spike/
.gitignore covers `*.wav`, `*.flac`, `evidence/`). The `bleed` subcommand
calls scarecrow's real STT path (Transcriber.transcribe_batch) but only ever
prints a non-empty-line COUNT, never the transcribed text itself.

Footguns worth knowing before reading the code below:

  * afplay is fire-and-forget to the DEFAULT OUTPUT device. That default
    output IS the far-end reference VPIO echo-cancels against -- if the
    default output changes mid-run (headphones plugged in, AirPlay, etc.)
    the measurement silently stops meaning what you think it means. Not
    guarded against here (device-switch scenarios are spike Task 1.5).
  * VPIO's post-enable tap format is 48kHz/5ch/non-interleaved float32 on
    this machine (Task 1.1 finding) -- channel 0 is used for the `bleed`
    STT path since Task 1.5's "extra channels are duplicates" question is
    still open (PM-9); this is a spike-scoped judgment call, not a verified
    production channel-selection policy.
  * kAudioDevicePropertyVolumeScalar is frequently NOT implemented on a
    device's master element (sometimes not at all on built-in mics) --
    `read_input_volume_scalar()` degrades to `None` rather than raising;
    every caller must treat `None` as "unavailable", not "0.0".
"""

from __future__ import annotations

import argparse  # noqa: F401
import ctypes
import ctypes.util  # noqa: F401
import logging  # noqa: F401
import math  # noqa: F401
import queue  # noqa: F401
import subprocess  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

import numpy as np  # noqa: F401
from _measure.audio_utils import _build_transcriber as _build_transcriber
from _measure.audio_utils import _load_mono_16k as _load_mono_16k
from _measure.audio_utils import _resample_linear as _resample_linear
from _measure.audio_utils import _start_playback as _start_playback
from _measure.audio_utils import _stop_playback as _stop_playback
from _measure.audio_utils import _WindowRms as _WindowRms
from _measure.bleed_helpers import _bleed_full_run as _bleed_full_run
from _measure.bleed_helpers import _bleed_transcribe_file as _bleed_transcribe_file
from _measure.bleed_helpers import _count_bleed_lines as _count_bleed_lines
from _measure.bleed_helpers import cmd_bleed as cmd_bleed
from _measure.cli import build_arg_parser as build_arg_parser
from _measure.cli import main as main
from _measure.constants import DEFAULT_BLEED_AUDIO as DEFAULT_BLEED_AUDIO
from _measure.constants import DEFAULT_BLEED_CHUNK_S as DEFAULT_BLEED_CHUNK_S
from _measure.constants import DEFAULT_BLEED_DURATION_S as DEFAULT_BLEED_DURATION_S
from _measure.constants import DEFAULT_DUCKING_CYCLES as DEFAULT_DUCKING_CYCLES
from _measure.constants import DEFAULT_DUCKING_WINDOW_S as DEFAULT_DUCKING_WINDOW_S
from _measure.constants import DUCKING_PASS_DELTA_DB as DUCKING_PASS_DELTA_DB
from _measure.constants import LOG as LOG
from _measure.constants import VOLUME_SCALAR_STABLE_EPS as VOLUME_SCALAR_STABLE_EPS
from _measure.coreaudio import _CA_HANDLE as _CA_HANDLE
from _measure.coreaudio import _ELEMENT_MAIN as _ELEMENT_MAIN
from _measure.coreaudio import _PROP_DEFAULT_INPUT as _PROP_DEFAULT_INPUT
from _measure.coreaudio import _PROP_VOLUME_SCALAR as _PROP_VOLUME_SCALAR
from _measure.coreaudio import _SCOPE_GLOBAL as _SCOPE_GLOBAL
from _measure.coreaudio import _SCOPE_INPUT as _SCOPE_INPUT
from _measure.coreaudio import _SYSTEM_OBJECT as _SYSTEM_OBJECT
from _measure.coreaudio import _VOLUME_UNAVAILABLE_LOGGED as _VOLUME_UNAVAILABLE_LOGGED
from _measure.coreaudio import (
    _AudioObjectPropertyAddress as _AudioObjectPropertyAddress,
)
from _measure.coreaudio import _get_coreaudio as _get_coreaudio
from _measure.coreaudio import (
    _get_default_input_device_id as _get_default_input_device_id,
)
from _measure.coreaudio import read_input_volume_scalar as read_input_volume_scalar
from _measure.ducking import cmd_ducking as cmd_ducking

# Reused harness building blocks (Task 1.1, verified on this machine).
# Importing -- not copy-pasting -- keeps the raw-stream config, VPIO setup,
# and WAV-writing behavior identical between the two spike scripts. Same
# directory, so this works whether run via `uv run .../measure.py` (script's
# own dir goes on sys.path[0]) or `python -m` from within aec_spike/.
from vpio_capture_spike import (
    DEFAULT_EVIDENCE_DIR,  # noqa: F401
    RAW_CHANNELS,  # noqa: F401
    RAW_DTYPE,  # noqa: F401
    RAW_SAMPLE_RATE,  # noqa: F401
    RAW_SUBTYPE,  # noqa: F401
    VPIO_TAP_BUFFER_SIZE,  # noqa: F401
    WRITE_QUEUE_MAXSIZE,  # noqa: F401
    WRITER_JOIN_TIMEOUT_S,  # noqa: F401
    RmsAccumulator,  # noqa: F401
    StreamHealth,  # noqa: F401
    _make_raw_callback,  # noqa: F401
    _make_vpio_tap,  # noqa: F401
    _setup_vpio,  # noqa: F401
    _suppress,  # noqa: F401
    _wav_writer_thread,  # noqa: F401
)

__all__ = [
    "DEFAULT_BLEED_AUDIO",
    "DEFAULT_BLEED_CHUNK_S",
    "DEFAULT_BLEED_DURATION_S",
    "DEFAULT_DUCKING_CYCLES",
    "DEFAULT_DUCKING_WINDOW_S",
    "DUCKING_PASS_DELTA_DB",
    "LOG",
    "VOLUME_SCALAR_STABLE_EPS",
    "_CA_HANDLE",
    "_ELEMENT_MAIN",
    "_PROP_DEFAULT_INPUT",
    "_PROP_VOLUME_SCALAR",
    "_SCOPE_GLOBAL",
    "_SCOPE_INPUT",
    "_SYSTEM_OBJECT",
    "_VOLUME_UNAVAILABLE_LOGGED",
    "_AudioObjectPropertyAddress",
    "_WindowRms",
    "_bleed_full_run",
    "_bleed_transcribe_file",
    "_build_transcriber",
    "_count_bleed_lines",
    "_get_coreaudio",
    "_get_default_input_device_id",
    "_load_mono_16k",
    "_resample_linear",
    "_start_playback",
    "_stop_playback",
    "build_arg_parser",
    "cmd_bleed",
    "cmd_ducking",
    "main",
    "read_input_volume_scalar",
]


if __name__ == "__main__":
    raise SystemExit(main())
