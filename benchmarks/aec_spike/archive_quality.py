#!/usr/bin/env python3
"""Archive-quality comparison tool -- VPIO AEC spike.

THROWAWAY SPIKE. Not part of the scarecrow production package: does not
modify `scarecrow/`, `pyproject.toml`, `uv.lock`, or `scripts/run_test_suite.sh`.
Full context: TASKS.md's active-plan pointer ->
~/Documents/Projects/.plans/scarecrow/signal-level-aec-2026-07-19-tasks.md
and the companion plan doc (signal-level-aec-2026-07-19.md).

Question this tool exists to answer, and ONLY this question: does enabling
VPIO (voice processing) degrade the near-end mic voice for **transcription**
and **speaker-diarization embeddings**, compared to an unprocessed capture?

Three subcommands:

  capture  -- record a short clip via the plain raw path (--vpio off, mirrors
              scarecrow/recorder.py's AudioRecorder exactly) or via the VPIO
              tap, channel 0 only (--vpio on). One capture per process run,
              fixed --duration.
  compare  -- transcribe both captures via scarecrow's real STT path and
              compute pyannote speaker embeddings for each, then print
              WER-or-counts and cosine similarity. CR-1: numbers only, NEVER
              transcript text.
  session  -- guided interactive A/B for a human reader: two ENTER-controlled
              rounds (VPIO off, then on) reading the same built-in passage
              (the Rainbow Passage -- no --reference-text file needed), then
              auto-runs `compare` against the two captures. Built on the same
              _capture_raw/_capture_vpio/_run_compare internals as `capture`/
              `compare` -- see _run_guided_round and _wait_for_enter_with_ticker.

Run contract:
    uv run --with pyobjc-framework-AVFoundation \\
        benchmarks/aec_spike/archive_quality.py <capture|compare|session> [args]

`--help` (top-level and per-subcommand) completes before any hardware/model
access -- see the deferred imports throughout this module. Building blocks
are reused -- not copy-pasted -- from vpio_capture_spike.py (Task 1.1) and
measure.py (Tasks 1.2/1.3), which are already verified on this machine; this
mirrors the "reuse, not clone" discipline both of those scripts already
follow (see measure.py's module docstring).

Footguns worth knowing before reading the code below:

  * VPIO-on and VPIO-off captures MUST be separate process runs, NEVER
    concurrent. Enabling VPIO processes the shared mic globally -- running
    both at once would make the "off" capture ALSO processed, destroying the
    whole point of the on/off comparison. `capture` only ever drives one
    path per invocation; there is no combined mode. `session` is the one
    exception, and it stays safe by construction: it runs the two rounds
    SEQUENTIALLY in one process (round 1 fully tears down -- including an
    explicit setVoiceProcessingEnabled_error_(False, ...), not just
    engine.stop() -- before round 2 ever calls _setup_vpio), never
    concurrently.
  * `session`'s stop signal is a bare ENTER keypress on the main thread while
    the audio callback/tap keeps running in the background -- pressing ENTER
    before any audio arrives yields a zero-frame WAV. _capture_raw/
    _capture_vpio detect this (EmptyCaptureError) and _run_guided_round
    deletes the empty file and re-prompts rather than handing compare a
    broken capture.
  * VPIO's post-enable tap format is 48kHz / 5-or-9 channels (machine- and
    session-dependent, see vpio_capture_spike.py's A-5 note) / non-
    interleaved float32. Channel 0 is used for the archive-quality capture
    (PM-9: "extra channels are duplicates" is a research assumption, not
    verified) -- the raw multi-channel tap data is sliced down to channel 0
    on a background thread, never inside the CoreAudio real-time callback.
  * CR-1 (hard safety rule): audio evidence is NEVER committed -- WAVs are
    written only under the gitignored evidence/ subdirectory (benchmarks/
    aec_spike/.gitignore covers `*.wav`, `*.flac`, `evidence/`). `compare`'s
    stdout is METRICS ONLY: WER, cosine similarity, and counts -- never
    transcribed text, never the --reference-text contents. If the pyannote
    embedding model cannot be loaded, that failure is caught and reported as
    `EMBEDDING_UNAVAILABLE: <reason>` rather than crashing the transcription
    half of the comparison.
"""

from __future__ import annotations

import argparse  # noqa: F401
import logging  # noqa: F401
import math  # noqa: F401
import queue  # noqa: F401
import re  # noqa: F401
import tempfile  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from collections.abc import Callable  # noqa: F401
from pathlib import Path  # noqa: F401
from typing import TYPE_CHECKING  # noqa: F401

import numpy as np  # noqa: F401
from _archive_quality.capture import _capture_raw as _capture_raw
from _archive_quality.capture import _capture_vpio as _capture_vpio
from _archive_quality.capture import _raw_format_str as _raw_format_str
from _archive_quality.capture import _rms_to_dbfs as _rms_to_dbfs
from _archive_quality.capture import _validate_label as _validate_label
from _archive_quality.capture import _vpio_format_str as _vpio_format_str
from _archive_quality.capture import cmd_capture as cmd_capture
from _archive_quality.cli import build_arg_parser as build_arg_parser
from _archive_quality.cli import main as main
from _archive_quality.compare import _cosine as _cosine
from _archive_quality.compare import _embed_wav as _embed_wav
from _archive_quality.compare import (
    _load_diarization_pipeline as _load_diarization_pipeline,
)
from _archive_quality.compare import _normalize_words as _normalize_words
from _archive_quality.compare import _run_compare as _run_compare
from _archive_quality.compare import _transcribe_wav as _transcribe_wav
from _archive_quality.compare import _word_error_rate as _word_error_rate
from _archive_quality.compare import cmd_compare as cmd_compare
from _archive_quality.constants import _WORD_RE as _WORD_RE
from _archive_quality.constants import (
    DEFAULT_CAPTURE_DURATION_S as DEFAULT_CAPTURE_DURATION_S,
)
from _archive_quality.constants import LOG as LOG
from _archive_quality.constants import RAINBOW_PASSAGE as RAINBOW_PASSAGE
from _archive_quality.constants import EmptyCaptureError as EmptyCaptureError
from _archive_quality.session import _run_guided_round as _run_guided_round
from _archive_quality.session import (
    _wait_for_enter_with_ticker as _wait_for_enter_with_ticker,
)
from _archive_quality.session import cmd_session as cmd_session

# Reused harness building blocks (Task 1.1/1.2/1.3, verified on this
# machine). Importing -- not copy-pasting -- keeps capture config, VPIO
# setup, WAV-writing, and STT plumbing identical across all three scripts.
# Same directory, so this works whether run via `uv run .../archive_quality.py`
# or `python -m` from within aec_spike/ (mirrors measure.py's own note).
from measure import (
    DEFAULT_BLEED_CHUNK_S,  # noqa: F401
    _build_transcriber,  # noqa: F401
    _load_mono_16k,  # noqa: F401
    _WindowRms,  # noqa: F401
)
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
    "DEFAULT_CAPTURE_DURATION_S",
    "LOG",
    "RAINBOW_PASSAGE",
    "_WORD_RE",
    "EmptyCaptureError",
    "_capture_raw",
    "_capture_vpio",
    "_cosine",
    "_embed_wav",
    "_load_diarization_pipeline",
    "_normalize_words",
    "_raw_format_str",
    "_rms_to_dbfs",
    "_run_compare",
    "_run_guided_round",
    "_transcribe_wav",
    "_validate_label",
    "_vpio_format_str",
    "_wait_for_enter_with_ticker",
    "_word_error_rate",
    "build_arg_parser",
    "cmd_capture",
    "cmd_compare",
    "cmd_session",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
