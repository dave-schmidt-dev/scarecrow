#!/usr/bin/env python3
"""Evaluate pyannote-audio speaker diarization on existing scarecrow recordings.

Runs diarization on mic and/or sys audio files, reports per-speaker statistics,
flags degenerate outputs, and writes human-reviewable timeline markdown.

Each audio file is diarized independently -- speaker IDs are local to one run
and cannot be compared across files.

Usage:
    uv sync --extra diarization
    uv run python benchmarks/bench_diarization.py \\
        ~/recordings/2026-04-03_16-14-24_signal-call-wmike-and-justin \\
        --clip-seconds 300 --num-speakers 3

    # Compare models:
    uv run python benchmarks/bench_diarization.py SESSION --model community-1

Prerequisites:
    1. Accept HuggingFace licenses (both required):
       - https://huggingface.co/pyannote/speaker-diarization-3.1
       - https://huggingface.co/pyannote/segmentation-3.0
    2. Set HF_TOKEN env var with your HuggingFace token
    3. ffmpeg must be installed (required by torchcodec)
"""

from __future__ import annotations

import argparse  # noqa: F401
import datetime  # noqa: F401
import json  # noqa: F401
import os  # noqa: F401
import shutil  # noqa: F401
import sys  # noqa: F401
import tempfile  # noqa: F401
import threading  # noqa: F401
import time  # noqa: F401
from dataclasses import dataclass, field  # noqa: F401
from pathlib import Path  # noqa: F401

import psutil  # noqa: F401
import soundfile as sf  # noqa: F401
from _bench_diarization.cli import MIN_AUDIO_SECONDS as MIN_AUDIO_SECONDS
from _bench_diarization.cli import MODEL_ALIASES as MODEL_ALIASES
from _bench_diarization.cli import OUTPUT_DIR as OUTPUT_DIR
from _bench_diarization.cli import main as main
from _bench_diarization.cli import preflight_checks as preflight_checks
from _bench_diarization.diarization import _compute_flags as _compute_flags
from _bench_diarization.diarization import load_pipeline as load_pipeline
from _bench_diarization.diarization import run_diarization as run_diarization
from _bench_diarization.input_prep import _make_audio_file as _make_audio_file
from _bench_diarization.input_prep import _parse_segment_number as _parse_segment_number
from _bench_diarization.input_prep import discover_audio_files as discover_audio_files
from _bench_diarization.input_prep import load_transcript as load_transcript
from _bench_diarization.input_prep import prepare_audio as prepare_audio
from _bench_diarization.models import AudioFile as AudioFile
from _bench_diarization.models import DiarResult as DiarResult
from _bench_diarization.models import SpeakerSegment as SpeakerSegment
from _bench_diarization.models import SpeakerStats as SpeakerStats
from _bench_diarization.models import TranscriptEntry as TranscriptEntry
from _bench_diarization.reports import _fmt_duration as _fmt_duration
from _bench_diarization.reports import _fmt_time as _fmt_time
from _bench_diarization.reports import (
    find_nearest_transcript as find_nearest_transcript,
)
from _bench_diarization.reports import write_session_report as write_session_report
from _bench_diarization.reports import write_summary_report as write_summary_report
from _bench_diarization.resources import ResourceMonitor as ResourceMonitor
from _bench_diarization.resources import ResourceSnapshot as ResourceSnapshot
from _bench_diarization.resources import peak_rss as peak_rss

__all__ = [
    "MIN_AUDIO_SECONDS",
    "MODEL_ALIASES",
    "OUTPUT_DIR",
    "AudioFile",
    "DiarResult",
    "ResourceMonitor",
    "ResourceSnapshot",
    "SpeakerSegment",
    "SpeakerStats",
    "TranscriptEntry",
    "_compute_flags",
    "_fmt_duration",
    "_fmt_time",
    "_make_audio_file",
    "_parse_segment_number",
    "discover_audio_files",
    "find_nearest_transcript",
    "load_pipeline",
    "load_transcript",
    "main",
    "peak_rss",
    "preflight_checks",
    "prepare_audio",
    "run_diarization",
    "write_session_report",
    "write_summary_report",
]


if __name__ == "__main__":
    main()
