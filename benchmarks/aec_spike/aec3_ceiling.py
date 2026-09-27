#!/usr/bin/env python3
"""Offline AEC3 ceiling test -- Stage C / Step 1, Signal-Level AEC plan.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
(Stage C - Step 1) and the companion plan doc (signal-level-aec-2026-07-19.md,
Sec.7 "Stage C fallback").

Question this script exists to answer, and ONLY this question: with IDEAL
(offline, post-hoc) alignment -- no live clock-drift problem in the way --
can WebRTC's AEC3 (via the `livekit` PyPI SDK's AudioProcessingModule)
cancel Scarecrow's real mic/sys echo bleed AT ALL? This establishes AEC3's
quality CEILING before any live-capture plumbing (the CoreAudio mic+tap
aggregate for clock unification, plan Sec.7 step 2) gets built. If AEC3
can't cancel the bleed even here, with every offline advantage, Stage C is
dead and the aggregate build is skipped entirely.

Pipeline: load session mic + sys FLACs mono @16kHz (matches scarecrow's own
STT rate -- an APM-native band, so no extra resample after cleaning) ->
estimate + correct bulk delay via cross-correlation (array-level trim, the
"offline luxury" a live capture doesn't get) -> optionally correct residual
clock-rate drift (windowed lag linear-fit -> ppm -> resample) -> run AEC3
frame-by-frame (10ms) with sys as the far-end reference -> transcribe RAW
and CLEANED mic in chunks -> classify each chunk as bleed (echo of a
nearby-in-time sys line) or near-end (real mic speech) -> report bleed
count, near-end-preservation count, and hand-coded ERLE.

`--diagnose` mode (`run_diagnose`): a FOLLOW-UP for when the normal run
above reports FAIL-ceiling on a fixture -- disambiguates WHY. Scarecrow's
actual capture path is mic via PortAudio/sounddevice + sys via a SEPARATE
CoreAudio process tap: two independent clock domains with no drift
compensation (the future mic+tap aggregate's kAudioSubTapDriftCompensationKey
is what would fix this live). If AEC3 fails because these two tracks drift
apart over time, that's fixable; if AEC3 fails even with ideal alignment,
it isn't. `--diagnose` (1) runs one continuous AEC3 pass with ONLY bulk-delay
alignment (no drift correction) and reports ERLE per time window -- a
degrading-over-time curve is the drift signature; (2) sweeps a wide range of
assumed drift ppm on a bounded sub-window, correcting + re-running AEC3 +
measuring ERLE at each point (fast: RMS-based, no transcription) to find
whether ANY ppm recovers strong cancellation; (3) confirms the best ppm
found with a real transcription-based bleed-line count against the
untouched baseline. Verdict: DRIFT-LIMITED (a ppm exists that restores
ERLE >= DRIFT_LIMITED_ERLE_DB and collapses the bleed count) means the
aggregate build is still justified; FUNDAMENTAL (no ppm helps) means AEC3
itself can't cancel this bleed profile regardless of alignment.

Run contract:
    uv run --with livekit benchmarks/aec_spike/aec3_ceiling.py [--session DIR]
        [--max-seconds N] [--chunk-seconds N] [--evidence-dir DIR]
    uv run --with livekit benchmarks/aec_spike/aec3_ceiling.py --diagnose
        [--session DIR] [--max-seconds N] [--time-window-seconds N]
        [--sweep-window-seconds N] [--sweep-ppm-min N] [--sweep-ppm-max N]
        [--sweep-coarse-step-ppm N] [--sweep-fine-radius-ppm N]
        [--sweep-fine-step-ppm N]

`--help` completes before any soundfile/scipy/livekit/scarecrow import --
see the deferred imports throughout this module (mirrors measure.py's own
discipline; see that module's docstring).

Footguns worth knowing before reading the code below:

  * **CRITICAL -- livekit's AudioProcessingModule frame-duration check is
    NOT a catchable Python exception.** `process_stream`/
    `process_reverse_stream` require EXACTLY a 10ms multiple of samples
    (`samples_per_channel == sample_rate * 0.01`, exactly). Feeding one
    partial/short frame does not raise `ValueError` -- it panics a Rust
    thread across the FFI boundary and **aborts the whole Python process
    with SIGABRT (exit 134)**, verified empirically during Step 0 of this
    spike. `_run_apm` below guards this by trimming both tracks down to a
    whole number of 10ms frames BEFORE the loop and asserting the sample
    rate divides evenly into 10ms chunks -- never feed it a trailing
    partial frame.
  * `AudioProcessingModule` needs no SFU/room/connection -- it is a pure
    local WebRTC wrapper class, confirmed standalone-usable in Step 0
    (synthetic pure-echo sanity check measured ~67.6dB reduction after 1s
    filter convergence).
  * Frame data is 16-bit signed PCM, interleaved by channel (`AudioFrame`'s
    own docstring). Both `bytes` and `bytearray` worked as input in Step 0
    testing (the class appears to copy into its own owned buffer either
    way) -- there is no observed need to pre-allocate a mutable buffer.
  * `set_stream_delay_ms` is a *hint* for AEC3's internal adaptive delay
    search, not a hard resync -- it "must be called if and only if echo
    processing is enabled" per the docstring. This script does the bulk
    alignment at the ARRAY level instead (offline luxury) and calls
    `set_stream_delay_ms(0)` afterward, since sub-frame residual delay is
    within AEC3's own adaptive range.
  * CR-1 (hard safety rule): the default fixture is the owner's MEDICAL
    session (PHI). This script's stdout/log output is METRICS ONLY -- line
    counts, dB, percentages, elapsed-second timestamps. It NEVER prints,
    logs, or returns transcribed text or any sys/mic line content. The
    cleaned WAV is written only under the gitignored evidence/ subdirectory
    (benchmarks/aec_spike/.gitignore already covers `*.wav`/`*.flac`/
    `evidence/` -- verified as part of this spike's own success checks).
  * Bleed matcher note: the transcript-level `scarecrow/echo_filter.py`
    (`EchoFilter`) this analysis originally reused was deleted 2026-07-19
    when signal-level AEC made it obsolete (see TASKS.md). Its public API
    (`is_echo`/`record_sys`) windowed on `time.monotonic()` (real
    wall-clock) anyway, which never fit this offline batch use case -- we
    want a window over the RECORDING's own elapsed-audio timestamps,
    computed long after the fact. `_is_duplicate_bleed_match` below is a
    standalone copy of just the pure matching algorithm (contiguous-run DP
    + Jaccard) from `EchoFilter._is_duplicate`, with the original class's
    wall-clock windowing dropped entirely rather than worked around --
    `_classify_bleed` already pre-filters entries by OUR OWN audio-time
    window before calling it, so the class's own recency cutoff had
    nothing left to do.
"""

from __future__ import annotations

import argparse  # noqa: F401
import logging  # noqa: F401
import math  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

import numpy as np  # noqa: F401
from _aec3_ceiling.alignment import _align_tracks as _align_tracks
from _aec3_ceiling.alignment import _bleed_match_window_s as _bleed_match_window_s
from _aec3_ceiling.alignment import _bulk_delay_trim as _bulk_delay_trim
from _aec3_ceiling.alignment import _estimate_drift_ppm as _estimate_drift_ppm
from _aec3_ceiling.alignment import _load_session_tracks as _load_session_tracks
from _aec3_ceiling.alignment import _xcorr_lag as _xcorr_lag
from _aec3_ceiling.apm import _run_apm as _run_apm
from _aec3_ceiling.apm import _transcribe_chunks as _transcribe_chunks
from _aec3_ceiling.apm import _write_evidence_wav as _write_evidence_wav
from _aec3_ceiling.bleed import _BLEED_MIN_CONSECUTIVE_RUN as _BLEED_MIN_CONSECUTIVE_RUN
from _aec3_ceiling.bleed import (
    _BLEED_SIMILARITY_THRESHOLD as _BLEED_SIMILARITY_THRESHOLD,
)
from _aec3_ceiling.bleed import _classify_bleed as _classify_bleed
from _aec3_ceiling.bleed import _is_duplicate_bleed_match as _is_duplicate_bleed_match
from _aec3_ceiling.ceiling import run as run
from _aec3_ceiling.cli import build_arg_parser as build_arg_parser
from _aec3_ceiling.cli import main as main
from _aec3_ceiling.constants import APM_SAMPLE_RATE as APM_SAMPLE_RATE
from _aec3_ceiling.constants import BULK_ALIGN_WINDOW_S as BULK_ALIGN_WINDOW_S
from _aec3_ceiling.constants import DEFAULT_EVIDENCE_DIR as DEFAULT_EVIDENCE_DIR
from _aec3_ceiling.constants import DEFAULT_MAX_SECONDS as DEFAULT_MAX_SECONDS
from _aec3_ceiling.constants import DEFAULT_SESSION_DIR as DEFAULT_SESSION_DIR
from _aec3_ceiling.constants import (
    DEFAULT_SWEEP_COARSE_STEP_PPM as DEFAULT_SWEEP_COARSE_STEP_PPM,
)
from _aec3_ceiling.constants import (
    DEFAULT_SWEEP_FINE_RADIUS_PPM as DEFAULT_SWEEP_FINE_RADIUS_PPM,
)
from _aec3_ceiling.constants import (
    DEFAULT_SWEEP_FINE_STEP_PPM as DEFAULT_SWEEP_FINE_STEP_PPM,
)
from _aec3_ceiling.constants import DEFAULT_SWEEP_PPM_MAX as DEFAULT_SWEEP_PPM_MAX
from _aec3_ceiling.constants import DEFAULT_SWEEP_PPM_MIN as DEFAULT_SWEEP_PPM_MIN
from _aec3_ceiling.constants import DEFAULT_SWEEP_WINDOW_S as DEFAULT_SWEEP_WINDOW_S
from _aec3_ceiling.constants import DEFAULT_TIME_WINDOW_S as DEFAULT_TIME_WINDOW_S
from _aec3_ceiling.constants import (
    DRIFT_LIMITED_BLEED_FRACTION as DRIFT_LIMITED_BLEED_FRACTION,
)
from _aec3_ceiling.constants import DRIFT_LIMITED_ERLE_DB as DRIFT_LIMITED_ERLE_DB
from _aec3_ceiling.constants import (
    DRIFT_LIMITED_ERLE_LIFT_DB as DRIFT_LIMITED_ERLE_LIFT_DB,
)
from _aec3_ceiling.constants import (
    DRIFT_PPM_CORRECTION_THRESHOLD as DRIFT_PPM_CORRECTION_THRESHOLD,
)
from _aec3_ceiling.constants import DRIFT_PPM_SANITY_MAX as DRIFT_PPM_SANITY_MAX
from _aec3_ceiling.constants import DRIFT_WINDOW_COUNT as DRIFT_WINDOW_COUNT
from _aec3_ceiling.constants import DRIFT_WINDOW_S as DRIFT_WINDOW_S
from _aec3_ceiling.constants import FRAME_MS as FRAME_MS
from _aec3_ceiling.constants import FRAME_SAMPLES as FRAME_SAMPLES
from _aec3_ceiling.constants import LOG as LOG
from _aec3_ceiling.constants import MAX_LAG_S as MAX_LAG_S
from _aec3_ceiling.diagnose import run_diagnose as run_diagnose
from _aec3_ceiling.erle import _classify_erle_shape as _classify_erle_shape
from _aec3_ceiling.erle import _drift_sweep as _drift_sweep
from _aec3_ceiling.erle import _erle_db as _erle_db
from _aec3_ceiling.erle import _sweep_point_erle as _sweep_point_erle
from _aec3_ceiling.erle import _time_resolved_erle as _time_resolved_erle
from _aec3_ceiling.erle import _windowed_erle_db as _windowed_erle_db

# Reused harness building blocks (measure.py, Tasks 1.2/1.3, verified on
# this machine). Importing -- not copy-pasting -- keeps the resampling
# algorithm (matches scarecrow/recorder.py's own resample EXACTLY) and STT
# plumbing identical across all aec_spike scripts. Same directory, so this
# works whether run via `uv run .../aec3_ceiling.py` or `python -m` from
# within aec_spike/ (mirrors measure.py's own note about archive_quality.py).
from measure import (
    DEFAULT_BLEED_CHUNK_S,  # noqa: F401
    _build_transcriber,  # noqa: F401
    _load_mono_16k,  # noqa: F401
    _resample_linear,  # noqa: F401
)

__all__ = [
    "APM_SAMPLE_RATE",
    "BULK_ALIGN_WINDOW_S",
    "DEFAULT_EVIDENCE_DIR",
    "DEFAULT_MAX_SECONDS",
    "DEFAULT_SESSION_DIR",
    "DEFAULT_SWEEP_COARSE_STEP_PPM",
    "DEFAULT_SWEEP_FINE_RADIUS_PPM",
    "DEFAULT_SWEEP_FINE_STEP_PPM",
    "DEFAULT_SWEEP_PPM_MAX",
    "DEFAULT_SWEEP_PPM_MIN",
    "DEFAULT_SWEEP_WINDOW_S",
    "DEFAULT_TIME_WINDOW_S",
    "DRIFT_LIMITED_BLEED_FRACTION",
    "DRIFT_LIMITED_ERLE_DB",
    "DRIFT_LIMITED_ERLE_LIFT_DB",
    "DRIFT_PPM_CORRECTION_THRESHOLD",
    "DRIFT_PPM_SANITY_MAX",
    "DRIFT_WINDOW_COUNT",
    "DRIFT_WINDOW_S",
    "FRAME_MS",
    "FRAME_SAMPLES",
    "LOG",
    "MAX_LAG_S",
    "_BLEED_MIN_CONSECUTIVE_RUN",
    "_BLEED_SIMILARITY_THRESHOLD",
    "_align_tracks",
    "_bleed_match_window_s",
    "_bulk_delay_trim",
    "_classify_bleed",
    "_classify_erle_shape",
    "_drift_sweep",
    "_erle_db",
    "_estimate_drift_ppm",
    "_is_duplicate_bleed_match",
    "_load_session_tracks",
    "_run_apm",
    "_sweep_point_erle",
    "_time_resolved_erle",
    "_transcribe_chunks",
    "_windowed_erle_db",
    "_write_evidence_wav",
    "_xcorr_lag",
    "build_arg_parser",
    "main",
    "run",
    "run_diagnose",
]


if __name__ == "__main__":
    raise SystemExit(main())
